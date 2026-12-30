"""Backup freshness, read from a file the snapshot tool leaves behind.

This module knows nothing about git, and nothing about how the backup is
taken. It reads one JSON file and reports how old it is.

That separation is the entire point. A backup job is watched by nobody: it
succeeds quietly and it fails quietly, so every way it can break is silent by
default, and closing those one at a time only closes the ones somebody thought
of. The fix is that the check must live somewhere OTHER than the thing being
checked -- a wedged snapshot script cannot report that it is wedged. The wiki
is what is already running and what someone already looks at, so the wiki is
where a stopped backup becomes visible.

What the wiki gains is one file read. It does not learn what a snapshot is.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

logger = logging.getLogger(__name__)

STATUS_FILENAME = ".vault-snapshot-status.json"
"""Written by `tools/vault-snapshot/snapshot.sh` into `WIKI_ROOT`.

Dot-prefixed, so every path in the storage layer already ignores it (it can
never surface as a page), and listed in the vault's own `.gitignore`, so the
timestamp moving on every run does not make every snapshot carry a diff.
"""

_TIMESTAMP_FORMAT = "%Y-%m-%dT%H:%M:%SZ"

_MAX_DETAIL = 300
"""Cap on strings that came from the status file.

`last_error` is whatever the snapshot tool captured -- git's stderr, say -- and
it is rendered into the banner on EVERY page. Left unbounded, one long failure
message would be pasted into every response the wiki serves until somebody
noticed. Escaping already keeps it safe (Jinja autoescape, verified against a
script-tag payload); length is the separate problem."""

State = Literal["absent", "unreadable", "failing", "unverified", "stale", "ok"]


@dataclass(frozen=True)
class SnapshotStatus:
    """What the last backup run claims, and whether that is worth a warning."""

    state: State
    headline: str
    detail: str = ""
    last_success: datetime | None = None
    last_verified: datetime | None = None
    consecutive_failures: int = 0

    @property
    def alarming(self) -> bool:
        """Whether a reader should be told without being asked.

        `absent` is deliberately NOT alarming. Most installs never set the
        snapshot tool up, and a wiki that nags forever about a backup nobody
        asked for teaches its readers to ignore the banner -- which would cost
        exactly the warning this whole mechanism exists to deliver. Once the
        file exists the tool IS installed, and from then on silence is
        treated as a problem rather than as consent.
        """
        return self.state in ("unreadable", "failing", "unverified", "stale")


def _clip(value: object) -> str:
    """Coerce an untrusted status-file field to a bounded single-line string."""
    if not isinstance(value, str):
        return ""
    text = " ".join(value.split())  # newlines would break the banner's one-line shape
    return text if len(text) <= _MAX_DETAIL else text[: _MAX_DETAIL - 1] + "\u2026"


def _parse_timestamp(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        return datetime.strptime(value, _TIMESTAMP_FORMAT).replace(tzinfo=UTC)
    except ValueError:
        return None


def _age_phrase(then: datetime, now: datetime) -> str:
    hours = max(0, int((now - then).total_seconds() // 3600))
    if hours < 1:
        return "less than an hour ago"
    if hours < 48:
        return f"{hours}h ago"
    return f"{hours // 24}d ago"


def read_snapshot_status(
    root: Path,
    *,
    stale_after_hours: int,
    now: datetime | None = None,
) -> SnapshotStatus:
    """Read `root`'s snapshot status file and judge it.

    Never raises. A backup-status reader that can take the wiki down has
    inverted its own purpose, so every failure to read or parse degrades to a
    reported state instead of an exception.
    """
    now = now or datetime.now(UTC)
    path = root / STATUS_FILENAME

    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return SnapshotStatus("absent", "No vault snapshot configured.")
    except OSError as exc:
        logger.warning("could not read %s: %s", path, exc)
        # `exc.strerror` ("Permission denied"), never `str(exc)` -- found
        # auditing this in round 47. An OSError stringifies with the
        # FILENAME it failed on ("[Errno 13] Permission denied:
        # '/srv/wiki_data/.vault-snapshot-status.json'"), and this
        # `detail` is rendered by `templates/base.html` -- the shell every
        # single page uses -- so one unreadable status file put the
        # server's absolute WIKI_ROOT on every page of the wiki, to every
        # reader, for as long as the permission problem lasted. That is
        # the same filesystem-layout disclosure the round-46 commit
        # ("stop a 500 from handing out the server's filesystem layout")
        # closed on the error path, arriving here in a 200 instead. The
        # operator still gets the full path: it is in the log line above,
        # which is where a path belongs.
        return SnapshotStatus(
            "unreadable",
            "Vault snapshot status could not be read.",
            _clip(exc.strerror or ""),
        )
    except UnicodeDecodeError:
        # `UnicodeDecodeError` is a ValueError, not an OSError -- found
        # auditing this in round 47. Neither arm above caught it, and the
        # `except ValueError` below guards only `json.loads`, which never
        # runs when the read itself raised, so a status file carrying one
        # byte that is not valid UTF-8 (a half-written file, one written by
        # a differently-configured tool) escaped this function entirely.
        # `templating.snapshot_banner()` has its own bare `except
        # Exception` and so survived, but `main.health()` calls this
        # directly and answered 500 -- breaking the docstring above,
        # `health()`'s own "the snapshot report NEVER changes the status
        # code", and SPEC §9.6, and pulling a working wiki out of a load
        # balancer over a backup file. The two tests that already covered
        # "a corrupt status file" both wrote their bodies with
        # `write_text(..., encoding="utf-8")`, which cannot produce a byte
        # this read would reject.
        logger.warning("could not decode %s as UTF-8", path)
        return SnapshotStatus("unreadable", "Vault snapshot status is not valid UTF-8.")

    try:
        data = json.loads(raw)
    except ValueError as exc:
        return SnapshotStatus("unreadable", "Vault snapshot status is not valid JSON.", _clip(str(exc)))
    if not isinstance(data, dict):
        return SnapshotStatus("unreadable", "Vault snapshot status is not an object.")

    failures = data.get("consecutive_failures")
    failures = failures if isinstance(failures, int) and failures > 0 else 0
    last_success = _parse_timestamp(data.get("last_success"))
    last_verified = _parse_timestamp(data.get("last_verified"))
    last_error = _clip(data.get("last_error"))
    verify_error = _clip(data.get("last_verify_error"))

    common: dict[str, Any] = {
        "last_success": last_success,
        "last_verified": last_verified,
        "consecutive_failures": failures,
    }

    # Ordered by what a reader most needs to act on. An active failure outranks
    # staleness because staleness is its symptom, and both outrank a failed
    # verification, which says the copy may be bad rather than missing.
    if failures:
        plural = "s" if failures > 1 else ""
        return SnapshotStatus(
            "failing",
            f"Vault snapshot has failed {failures} time{plural} in a row.",
            last_error,
            **common,
        )

    if last_success is None:
        return SnapshotStatus("stale", "Vault snapshot has never recorded a success.", last_error, **common)

    if stale_after_hours > 0 and (now - last_success).total_seconds() > stale_after_hours * 3600:
        return SnapshotStatus(
            "stale",
            f"Vault was last backed up {_age_phrase(last_success, now)}.",
            f"Expected at most {stale_after_hours}h between snapshots.",
            **common,
        )

    if verify_error:
        # The snapshots are running; a restore of them did not come back
        # byte-identical. That is worse news than a missed tick, not better.
        return SnapshotStatus(
            "unverified",
            "Vault snapshots are running, but the last restore check failed.",
            verify_error,
            **common,
        )

    return SnapshotStatus("ok", f"Vault backed up {_age_phrase(last_success, now)}.", **common)
