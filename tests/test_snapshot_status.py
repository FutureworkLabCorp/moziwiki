"""Tests for the vault-snapshot status report (`wiki_api/snapshot_status.py`).

The point of this feature is that a backup which stops gets NOTICED, so the
tests that matter most here are the ones about staying quiet when there is
nothing to say (a banner nobody trusts warns nobody) and about never letting
the report itself break a page.
"""

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from wiki_api.snapshot_status import STATUS_FILENAME, read_snapshot_status

NOW = datetime(2026, 8, 18, 12, 0, tzinfo=UTC)


def _stamp(when: datetime) -> str:
    return when.strftime("%Y-%m-%dT%H:%M:%SZ")


def _write(root: Path, **fields: object) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    record = {
        "schema": 1,
        "last_run": _stamp(NOW),
        "last_success": _stamp(NOW),
        "last_error": None,
        "consecutive_failures": 0,
        "last_verified": _stamp(NOW),
        "last_verify_error": None,
    }
    record.update(fields)
    path = root / STATUS_FILENAME
    path.write_text(json.dumps(record), encoding="utf-8")
    return path


def _read(root: Path, hours: int = 24):
    return read_snapshot_status(root, stale_after_hours=hours, now=NOW)


def test_no_status_file_is_quiet_not_alarming(tmp_path: Path) -> None:
    """Absence means "no snapshot tool here", not "the backup broke".

    Most installs never set the tool up. A wiki that warns forever about a
    backup nobody asked for trains its readers to scroll past the banner --
    which would spend the one warning this whole mechanism exists to deliver.
    """
    status = _read(tmp_path)
    assert status.state == "absent"
    assert not status.alarming


def test_recent_success_is_not_alarming(tmp_path: Path) -> None:
    _write(tmp_path, last_success=_stamp(NOW - timedelta(hours=1)))
    status = _read(tmp_path)
    assert status.state == "ok"
    assert not status.alarming


def test_success_older_than_the_threshold_is_stale(tmp_path: Path) -> None:
    _write(tmp_path, last_success=_stamp(NOW - timedelta(hours=30)))
    status = _read(tmp_path)
    assert status.state == "stale"
    assert status.alarming
    assert "30h ago" in status.headline


def test_zero_threshold_turns_the_staleness_check_off(tmp_path: Path) -> None:
    """`0` is the opt-out, and it must not also suppress real failures."""
    _write(tmp_path, last_success=_stamp(NOW - timedelta(days=90)))
    assert _read(tmp_path, hours=0).state == "ok"

    _write(tmp_path, consecutive_failures=2, last_error="boom")
    assert _read(tmp_path, hours=0).state == "failing"


def test_consecutive_failures_outrank_staleness(tmp_path: Path) -> None:
    """Staleness is the symptom; the failure is the thing to act on."""
    _write(
        tmp_path,
        last_success=_stamp(NOW - timedelta(hours=30)),
        consecutive_failures=3,
        last_error="git add failed",
    )
    status = _read(tmp_path)
    assert status.state == "failing"
    assert "3 times" in status.headline
    assert status.detail == "git add failed"


def test_a_failed_restore_check_is_alarming_even_while_snapshots_succeed(
    tmp_path: Path,
) -> None:
    """Snapshots landing is not the same as snapshots being restorable.

    This is the state where every commit looks healthy and the copy is not
    usable -- exactly what the weekly byte-comparison exists to surface.
    """
    _write(tmp_path, last_verify_error="MISMATCH 1: notes/a.md")
    status = _read(tmp_path)
    assert status.state == "unverified"
    assert status.alarming


def test_never_succeeded_is_stale_not_ok(tmp_path: Path) -> None:
    _write(tmp_path, last_success=None)
    status = _read(tmp_path)
    assert status.state == "stale"
    assert status.alarming


@pytest.mark.parametrize("body", ["{ not json", '"a string"', "[1, 2]", ""])
def test_a_corrupt_status_file_is_reported_not_raised(tmp_path: Path, body: str) -> None:
    """A present-but-broken file IS alarming (unlike absence): the tool wrote
    it, so something is wrong. It must never raise -- a backup-status reader
    that can take the wiki down has inverted its own purpose."""
    tmp_path.mkdir(parents=True, exist_ok=True)
    (tmp_path / STATUS_FILENAME).write_text(body, encoding="utf-8")
    status = _read(tmp_path)
    assert status.state == "unreadable"
    assert status.alarming


def test_a_status_file_that_is_not_valid_utf8_is_reported_not_raised(tmp_path: Path) -> None:
    """Regression test for a confirmed round-47 audit finding: every "corrupt
    file" case above writes its body with `write_text(..., encoding="utf-8")`,
    so none of them could ever produce the one failure the reader did not
    handle. `read_text(encoding="utf-8")` raises `UnicodeDecodeError`, which is
    a ValueError -- caught by neither the `except FileNotFoundError` nor the
    `except OSError` around the read, and the `except ValueError` further down
    guards only `json.loads`. A half-written status file took the reader out
    with it."""
    tmp_path.mkdir(parents=True, exist_ok=True)
    (tmp_path / STATUS_FILENAME).write_bytes(b'{"last_success": "2026-08-18T12:00:00Z\xff"}')
    status = _read(tmp_path)
    assert status.state == "unreadable"
    assert status.alarming


def test_garbage_field_types_do_not_raise(tmp_path: Path) -> None:
    """The file is written by a shell tool; nothing enforces its types."""
    _write(
        tmp_path,
        last_success=12345,
        consecutive_failures="lots",
        last_error=["not", "a", "string"],
        last_verify_error={"nope": True},
    )
    status = _read(tmp_path)
    assert status.state == "stale"  # unparseable timestamp == no known success
    assert status.consecutive_failures == 0


def test_unreadable_directory_does_not_raise(tmp_path: Path) -> None:
    """`root` itself being gone is a real state during a botched restore."""
    assert read_snapshot_status(tmp_path / "nope", stale_after_hours=24, now=NOW).state == "absent"


# -- how it surfaces ------------------------------------------------------


def test_health_reports_the_snapshot_state_without_failing(client, tmp_path: Path) -> None:
    """A backup that is behind must NOT fail a health check: that would pull a
    working wiki out of a load balancer over something unrelated to serving."""
    _write(tmp_path / "wiki", last_success=_stamp(datetime.now(UTC) - timedelta(days=5)))
    resp = client.get("/health")
    assert resp.status_code == 200
    assert resp.json()["status"] == "ok"
    assert resp.json()["snapshot"] == "stale"


def test_banner_appears_on_a_page_when_the_backup_is_behind(client, tmp_path: Path) -> None:
    _write(tmp_path / "wiki", last_success=_stamp(datetime.now(UTC) - timedelta(days=5)))
    body = client.get("/wiki").text
    assert 'class="vault-warning"' in body
    assert "Vault was last backed up" in body


def test_no_banner_when_there_is_nothing_to_say(client, tmp_path: Path) -> None:
    assert 'class="vault-warning"' not in client.get("/wiki").text  # no status file at all
    _write(tmp_path / "wiki", last_success=_stamp(datetime.now(UTC)))
    assert 'class="vault-warning"' not in client.get("/wiki").text


def test_a_corrupt_status_file_still_renders_the_page(client, tmp_path: Path) -> None:
    """The banner runs on every render, error pages included. If reading it
    could raise, one bad byte in a status file would take the wiki down."""
    root = tmp_path / "wiki"
    root.mkdir(parents=True, exist_ok=True)
    (root / STATUS_FILENAME).write_text("\x00\x01 not json", encoding="utf-8")
    resp = client.get("/wiki")
    assert resp.status_code == 200
    assert 'class="vault-warning"' in resp.text


def test_health_survives_a_status_file_that_is_not_valid_utf8(client, tmp_path: Path) -> None:
    """The other half of the same round-47 finding, and the one that hurt:
    `main.health()` calls the reader with no guard of its own (the HTML banner
    has `templating.snapshot_banner()`'s bare `except Exception`, which is why
    the page kept rendering while `/health` did not). A liveness probe answering
    500 pulls a working wiki out of the load balancer over a backup file --
    exactly what SPEC §9.6 and this endpoint's own docstring rule out."""
    root = tmp_path / "wiki"
    root.mkdir(parents=True, exist_ok=True)
    (root / STATUS_FILENAME).write_bytes(b"\xff\xfe not utf-8 at all")

    resp = client.get("/health")
    assert resp.status_code == 200
    assert resp.json()["status"] == "ok"
    assert resp.json()["snapshot"] == "unreadable"


def test_a_huge_error_string_is_clipped(tmp_path: Path) -> None:
    """`last_error` is whatever the shell tool captured -- git's stderr, say --
    and it lands in the banner on EVERY page. Escaping makes it safe; length is
    a separate problem, and unbounded it would be pasted into every response the
    wiki serves."""
    _write(tmp_path, consecutive_failures=1, last_error="x" * 5000)
    status = _read(tmp_path)
    assert len(status.detail) <= 300
    assert status.detail.endswith("…")


def test_a_multiline_error_is_flattened(tmp_path: Path) -> None:
    """git errors are multi-line; the banner is one line."""
    _write(tmp_path, consecutive_failures=1, last_error="line one\nline two\n\n  line three")
    assert _read(tmp_path).detail == "line one line two line three"


def test_error_strings_reach_the_page_escaped(client, tmp_path: Path) -> None:
    """Regression guard for the failure this project has actually shipped
    before (the f-string templating era): a status file is written by a tool
    outside this app, so its strings are untrusted input rendered into HTML."""
    _write(
        tmp_path / "wiki",
        last_success=_stamp(datetime.now(UTC)),
        consecutive_failures=1,
        last_error="</strong><script>alert(1)</script>",
    )
    body = client.get("/wiki").text
    assert "<script>alert(1)</script>" not in body
    assert "&lt;script&gt;" in body


def test_a_bare_client_does_not_read_the_real_vault(tmp_path: Path) -> None:
    """tests/test_errors.py builds `TestClient(app)` without the `client`
    fixture. Before the autouse isolation those renders read the developer's
    own ./wiki_data, so an unrelated assertion would have started failing the
    day that vault's backup went stale -- confirmed by making it stale."""
    from fastapi.testclient import TestClient  # noqa: PLC0415

    from wiki_api.main import app  # noqa: PLC0415

    resp = TestClient(app, raise_server_exceptions=False).get("/wiki/does-not-exist.md")
    assert resp.status_code == 404
    assert 'class="vault-warning"' not in resp.text


def test_an_unreadable_status_file_does_not_put_the_vault_path_in_the_banner(tmp_path):
    """`detail` is rendered by `templates/base.html`, the shell EVERY page
    uses, so anything in it is shown to every reader of the wiki.

    An OSError stringifies with the filename it failed on, so `str(exc)`
    put the server's absolute WIKI_ROOT on every page for as long as the
    permission problem lasted -- the same filesystem-layout disclosure
    round 46 closed on the error path, arriving in a 200 instead. The
    operator still gets the full path, in the log line.
    """
    status = tmp_path / STATUS_FILENAME
    status.write_text("{}", encoding="utf-8")
    status.chmod(0)
    try:
        result = read_snapshot_status(tmp_path, stale_after_hours=24)
    finally:
        status.chmod(0o644)

    assert result.state == "unreadable"
    assert str(tmp_path) not in result.detail
    assert STATUS_FILENAME not in result.detail
    # Still says something actionable, rather than going blank.
    assert result.detail
