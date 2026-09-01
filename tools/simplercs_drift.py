"""How far behind is the pinned SimpleRCS, and behind WHAT.

`pyproject.toml` pins `simple_rcs` to one commit of a FORK
(FutureworkLabCorp/SimpleRCS), and that pin is old on purpose: 21 tests in this
suite assert the behaviour of the build it names, because `storage/local.py`'s
whole corruption-defence layer exists to survive that build's HEAD-detection
false positive. Upstream has since fixed exactly that. So the pin is a
decision, not neglect -- and a decision whose cost nobody measures decays into
a habit. `tools/vault-snapshot/snapshot.sh`, in its "step 5: size" block, says
it for the other threshold this project wrote down and then gave itself no way
to observe: "a threshold nobody measures is not a decision criterion, it is a
sentence in a document". This is that measurement for the pin.

It prints a distance. It bumps nothing, and it decides nothing -- moving the
pin is its own piece of work, and `docs/SPEC.md` section 10 records what that
work is and what has to be re-derived before it can start.

TWO distances, because they answer different questions:

  pin  -> fork main   what THIS project has not picked up.
  fork -> parent      what the FORK itself has not picked up. The fork carries
                      zero tags; the tags and the PyPI release `simple-rcs` are
                      cut on the parent, wkpark/SimpleRCS. Reported alone, "N
                      commits behind" reads as "N behind the release line",
                      which is false in both directions.

Deliberately NOT wired into `snapshot.sh`. That job runs unattended every 15
minutes, and section 9.6 is a list of eight ways a job like that stopped
without saying so; a github.com call inside it adds failure modes (captive
portal, DNS, the anonymous 60/hour rate limit) that have nothing to do with
backups. A backup that goes red for reasons that are not about backups is how
a person learns to stop reading its warnings. This is a by-hand tool, run when
someone is asking the question.

Nothing here imports `simple_rcs`: `wiki_api/storage/local.py` stays the single
reference point to that dependency (README.md's architecture note says so, and
it should keep being true). Whether the defect the guards are built around is
still present is asserted offline, every suite run, by
`tests/test_simplercs_pin.py`.
"""

from __future__ import annotations

import json
import os
import re
import sys
import tomllib
import urllib.request
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
FORK = "FutureworkLabCorp/SimpleRCS"
PARENT = "wkpark/SimpleRCS"

_LABEL = 18  # column the report's values start at

#: A git commit ref at the end of a PEP 508 requirement. Matched explicitly
#: rather than by splitting on the last "@": a requirement can stop being a git
#: pin at all (`simple_rcs>=0.2.6`, once the source moves to PyPI), and this
#: tool has to be able to SAY that rather than mis-parse it into a sha-shaped
#: string. `tests/test_simplercs_pin.py` matches the same shape the same way.
_GIT_COMMIT_REF = re.compile(r"@(?P<rev>[0-9a-fA-F]{40})\s*$")

#: A PEP 508 requirement's project name: everything before extras, a version
#: specifier, an `@ url`, or an environment marker. Parsed rather than matched
#: on the whole string because `simple_rcs @ git+...`, `simple-rcs`,
#: `simple_rcs[extra]` and `simple_rcs>=0.2.6` are all the same project -- and
#: the last of those is precisely the shape that appears when the pin's SOURCE
#: moves to PyPI. Recognising it as "not simple_rcs at all" would report that
#: event as "the dependency is gone", which is a different and wronger thing.
_REQUIREMENT_NAME = re.compile(r"^\s*(?P<name>[A-Za-z0-9][A-Za-z0-9._-]*)")


def _is_simple_rcs(requirement: str) -> bool:
    """PEP 503 name equality -- `simple_rcs` and `simple-rcs` are one project."""
    found = _REQUIREMENT_NAME.match(requirement)
    return found is not None and re.sub(r"[-_.]+", "-", found["name"]).lower() == "simple-rcs"


def requirement() -> str | None:
    """The `simple_rcs` requirement string as `pyproject.toml` declares it.

    Read from the file, not from the installed distribution: the installed
    dist reports version `0.1.0` no matter which commit it was built from, so
    it can answer neither of this tool's two questions. `pyproject.toml` is
    also the thing a person can edit.
    """
    data = tomllib.loads((REPO / "pyproject.toml").read_text(encoding="utf-8"))
    return next(
        (spec for spec in data["project"]["dependencies"] if _is_simple_rcs(spec)),
        None,
    )


def get(url: str, label: str = "") -> dict | list | None:
    """GitHub's REST API, best-effort.

    Every failure -- offline, DNS, the 60/hour rate limit, a renamed repo --
    prints a line under `label` and returns None. A report that raises on
    captive-portal wifi teaches people not to run it, and the half of this
    file's question that must never depend on the network is already answered
    by the test module.

    `label` is the caller's own row heading, printed here rather than by the
    caller so that a failed measurement still says WHICH measurement failed.
    Two unlabelled "could not reach github.com" lines are a report that has
    lost the thing it was reporting on.
    """
    request = urllib.request.Request(  # noqa: S310 -- literal https host, built above
        url,
        headers={"Accept": "application/vnd.github+json"},
    )
    token = os.environ.get("GITHUB_TOKEN", "")
    if token:
        # Only to lift the 60/hour anonymous rate limit. Never required: this
        # reads two public repositories.
        request.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(request, timeout=15) as response:  # noqa: S310 -- literal https host
            return json.load(response)
    except (OSError, ValueError) as exc:
        # OSError covers URLError/HTTPError (both subclass it) and the socket
        # timeout; ValueError covers a body that is not the JSON we asked for.
        print(f"{label:{_LABEL}}(could not reach github.com: {exc})")
        return None


def compare(base: str, head: str, label: str) -> dict | list | None:
    """`base...head` on the fork. Cross-repo refs use `owner:repo:ref`."""
    return get(f"https://api.github.com/repos/{FORK}/compare/{base}...{head}", label)


def _count(diff: object, field: str, label: str) -> int | None:
    """The one number out of a compare response, or a line saying it is not there.

    A 200 whose body is not the comparison we asked for is a real event -- a
    renamed default branch, an API change -- and the one thing it must not do
    is print nothing, which reads exactly like "no drift".
    """
    if not isinstance(diff, dict) or not isinstance(diff.get(field), int):
        print(f"{label:{_LABEL}}(github.com answered, but not with a comparison -- has the API changed?)")
        return None
    return diff[field]


def report_pin_to_fork(pin: str) -> None:
    """What this project has not picked up, newest first."""
    label = "pin -> fork main"
    diff = compare(pin, "main", label)
    if diff is None:
        return  # get() already printed why, under this label
    behind = _count(diff, "ahead_by", label)  # commits main has that the pin does not
    if behind is None:
        return
    print(f"{label:{_LABEL}}{behind} commits behind ({FORK}@main)")
    if not behind:
        return
    # `commits` is oldest-first and capped at 250 by the API; `ahead_by` is
    # exact, so the count below is trustworthy even when the list is truncated.
    for commit in reversed(diff.get("commits", [])[-5:]):
        print(f"{'':{_LABEL}}  {commit['sha'][:8]} {commit['commit']['message'].splitlines()[0]}")
    if behind > 5:
        print(f"{'':{_LABEL}}  ... and {behind - 5} older")


def report_fork_to_parent() -> None:
    """What the fork has not picked up -- and where releases actually happen."""
    label = "fork -> parent"
    diff = compare(f"{PARENT.replace('/', ':')}:main", f"{FORK.replace('/', ':')}:main", label)
    if diff is None:
        return
    behind = _count(diff, "behind_by", label)  # commits the parent has that the fork does not
    if behind is None:
        return
    print(f"{label:{_LABEL}}{behind} commits behind ({PARENT}@main)")

    # Checked, not assumed: "the fork has no tags" is the fact that makes the
    # number above necessary, and it is also the fact most likely to quietly
    # stop being true. If it does, pyproject.toml's comment needs rewriting.
    tags = get(f"https://api.github.com/repos/{FORK}/tags")
    if not isinstance(tags, list):
        return
    if tags:
        names = ", ".join(tag.get("name", "?") for tag in tags[:5])
        print(f"{'':{_LABEL}}  the fork now carries tags of its own ({names}) --")
        print(f"{'':{_LABEL}}  pyproject.toml's comment says it does not. Re-check it.")
    else:
        print(f"{'':{_LABEL}}  the fork carries no tags of its own -- tags and the PyPI")
        print(f"{'':{_LABEL}}  release `simple-rcs` are cut on {PARENT}.")


def main() -> int:
    spec = requirement()
    if spec is None:
        print("simple_rcs is no longer in pyproject.toml's dependencies -- docs/SPEC.md section 10.")
        return 0

    found = _GIT_COMMIT_REF.search(spec)
    if found is None:
        # Not a failure of this tool: the pin's SOURCE moved (PyPI, or the
        # parent). Saying which shape it is now beats guessing at a distance
        # that no longer has a base commit to measure from. The loud failure
        # for this belongs to tests/test_simplercs_pin.py, which runs.
        print(f"{'pin':{_LABEL}}{spec}")
        print(f"{'':{_LABEL}}no longer pinned to a git commit -- the source moved.")
        print(f"{'':{_LABEL}}There is no base commit to measure a distance from;")
        print(f"{'':{_LABEL}}docs/SPEC.md section 10 has to be re-derived, and so does this.")
        return 0

    pin = found["rev"]
    print(f"{'pin':{_LABEL}}{FORK}@{pin[:8]}  (declared in pyproject.toml)")
    print(f"{'':{_LABEL}}the guards' precondition is asserted offline by")
    print(f"{'':{_LABEL}}tests/test_simplercs_pin.py -- run that, not this, to ask")
    print(f"{'':{_LABEL}}whether the defect is still there.")
    print()
    report_pin_to_fork(pin)
    print()
    report_fork_to_parent()
    print()
    print("moving the pin is its own piece of work -- docs/SPEC.md section 10.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
