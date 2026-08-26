"""Tests for `tools/vault-snapshot/snapshot.sh`.

The script had no automated coverage at all, which is a strange gap for the
one component whose entire design premise (docs/SPEC.md §9.6) is that it fails
SILENTLY -- eight of its defects were found by review precisely because none of
them announced themselves. `test_snapshot_status.py` covers the wiki's side of
that contract, the JSON reader; this covers the side that writes the JSON.

Runs the real script as a subprocess against a throwaway vault. That is the
only way to test it: its logic is control flow over `git`, `du` and the
filesystem, so anything that stubbed those would be testing the stub.

`WIKI_URL` is pointed at a dead port on purpose. The reconcile step is a
`curl` at whatever `WIKI_URL` names, and the developer running these tests
very likely has the real wiki on :8000 -- a test that POSTed `/reconcile` to
it would write versions into the actual vault.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

TOOL_DIR = Path(__file__).resolve().parent.parent / "tools" / "vault-snapshot"

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="the snapshot tool is git")


def _run(script: str, vault: Path, **env: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 -- fixed argv, no shell
        ["/bin/bash", str(TOOL_DIR / script)],
        capture_output=True,
        text=True,
        timeout=120,
        env={
            **os.environ,
            "VAULT_ROOT": str(vault),
            # A port nothing listens on: the reconcile step is best-effort and
            # logs a skip, which is the documented behaviour on a machine where
            # the wiki is not running.
            "WIKI_URL": "http://127.0.0.1:1",
            # The weekly restore proof clones the repo; it has its own value but
            # it is not what these tests are about, and it makes them slow.
            "VERIFY_EVERY_DAYS": "0",
            **env,
        },
    )


@pytest.fixture
def vault(tmp_path: Path) -> Path:
    """A vault that is its own git repository, set up the documented way.

    Through `init-vault-repo.sh` rather than a hand-rolled `git init`, because
    the rule files it installs (`* -text`) are the reason that script exists --
    a vault initialised without them looks fine until the day someone restores
    it.
    """
    root = tmp_path / "vault"
    root.mkdir()
    (root / "note.md").write_text("hello\n", encoding="utf-8")
    (root / ".srcs").mkdir()
    (root / ".srcs" / "note.md.srcs").write_text("history\n", encoding="utf-8")

    result = subprocess.run(  # noqa: S603 -- fixed argv, no shell
        ["/bin/bash", str(TOOL_DIR / "init-vault-repo.sh"), str(root), str(tmp_path / "vault.git")],
        capture_output=True,
        text=True,
        timeout=120,
        env={**os.environ, "GIT_CONFIG_GLOBAL": str(tmp_path / "gitconfig")},
    )
    assert result.returncode == 0, result.stdout + result.stderr
    return root


def test_a_snapshot_run_reports_both_sizes(vault: Path) -> None:
    """Two numbers, not one. The vault is what has to be replicated; the repo
    is what this strategy costs to replicate it (SPEC §4.10 D12). Only the
    second separates "the vault got big" from "git is a bad fit for it"."""
    result = _run("snapshot.sh", vault)

    assert result.returncode == 0, result.stdout + result.stderr
    assert re.search(r"size: vault \d+\.\d MiB, snapshot repo \d+\.\d MiB", result.stdout), result.stdout


def test_the_size_warning_fires_once_the_vault_is_over_the_mark(vault: Path) -> None:
    result = _run("snapshot.sh", vault, SIZE_WARN_MB="1")

    assert result.returncode == 0, result.stdout + result.stderr
    assert "over the 1 MiB mark" not in result.stdout, "this vault is tiny, so the mark is not reached at 1 MiB"

    big = vault / "big.md"
    big.write_text("x" * 2_000_000, encoding="utf-8")
    result = _run("snapshot.sh", vault, SIZE_WARN_MB="1")

    assert "over the 1 MiB mark" in result.stdout, result.stdout
    assert "git-vs-restic" in result.stdout, "and it names the decision it exists to trigger"


def test_the_size_warning_can_be_turned_off(vault: Path) -> None:
    (vault / "big.md").write_text("x" * 2_000_000, encoding="utf-8")

    result = _run("snapshot.sh", vault, SIZE_WARN_MB="0")

    assert "size: vault" in result.stdout, "the measurement still happens"
    assert "over the" not in result.stdout


def test_a_non_numeric_threshold_warns_and_falls_back_instead_of_disabling_itself(vault: Path) -> None:
    """The failure `VERIFY_EVERY_DAYS` actually shipped with, on the setting
    added next to it: a value that is not a number must not become "never
    warn". That one wedged the restore proof permanently while every run kept
    reporting success (SPEC §9.6)."""
    (vault / "big.md").write_text("x" * 2_000_000, encoding="utf-8")

    result = _run("snapshot.sh", vault, SIZE_WARN_MB="abc")

    assert "SIZE_WARN_MB='abc' is not a whole number -- falling back to 500" in result.stdout
    assert "size: vault" in result.stdout, "and the run carries on"


def test_the_reported_size_is_rounded_not_truncated(vault: Path) -> None:
    """Truncation reports a vault as smaller than it is, which is the same
    direction as a guard that fails into looking healthy -- and this number
    exists to be read against a threshold."""
    (vault / "pad.md").write_text("x" * 3_700_000, encoding="utf-8")

    result = _run("snapshot.sh", vault)

    reported = re.search(r"size: vault (\d+\.\d) MiB", result.stdout)
    assert reported, result.stdout
    measured_kb = int(
        subprocess.run(  # noqa: S603 -- fixed argv, no shell
            ["du", "-sk", str(vault)],  # noqa: S607 -- via $PATH on purpose, same as test_main.py
            capture_output=True,
            text=True,
            check=True,
        ).stdout.split()[0]
    )
    expected = f"{round(measured_kb / 1024, 1):.1f}"
    assert reported.group(1) == expected, f"{reported.group(1)} != {expected} (from {measured_kb} KB)"


def test_the_run_records_its_own_status_for_the_wiki_to_read(vault: Path) -> None:
    """The half of SPEC §9.6 that makes a stopped backup visible: the checker
    has to be something other than the thing being checked, so the script
    leaves a file and the wiki reads it."""
    result = _run("snapshot.sh", vault)

    assert result.returncode == 0, result.stdout + result.stderr
    status = vault / ".vault-snapshot-status.json"
    assert status.exists()

    from wiki_api.snapshot_status import read_snapshot_status

    assert read_snapshot_status(vault, stale_after_hours=24).state == "ok"


def test_a_vault_that_is_not_its_own_repository_is_refused(tmp_path: Path) -> None:
    """The measured accident this guard exists for: `git -C` walks UP, so an
    uninitialised vault inside a project checkout answers with the PROJECT
    repo -- and the snapshot would commit whatever work was pending there,
    authored by `vault-snapshot`."""
    outer = tmp_path / "project"
    outer.mkdir()
    subprocess.run(  # noqa: S603 -- fixed argv, no shell
        ["git", "init", "-q", str(outer)],  # noqa: S607 -- via $PATH on purpose, same as test_main.py
        check=True,
        timeout=60,
        env={**os.environ, "GIT_CONFIG_GLOBAL": str(tmp_path / "gitconfig")},
    )
    inner = outer / "wiki_data"
    inner.mkdir()
    (inner / "note.md").write_text("hello\n", encoding="utf-8")

    result = _run("snapshot.sh", inner)

    assert result.returncode != 0
    assert "is not its own git repo" in result.stdout, result.stdout
    assert "init-vault-repo.sh" in result.stdout, "and it says what to run"


def _git(*args: str, cwd: Path | None = None, **env: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 -- fixed argv, no shell
        ["git", *args],  # noqa: S607 -- via $PATH on purpose, same as test_main.py
        capture_output=True,
        text=True,
        check=True,
        timeout=60,
        cwd=cwd,
        env={**os.environ, **env},
    )


def test_a_hand_made_vault_adopts_the_per_machine_branch_before_its_first_commit(tmp_path: Path) -> None:
    """A vault made with a bare `git init` still has to land on
    `snapshot/<hostname>`, or two machines pushing to one remote collide on
    `main` -- which is the whole reason the branch is per-machine.

    Adoption is only offered while the branch is UNBORN: with no commit there
    is no tree to check out, so re-pointing HEAD leaves the live `.md` files
    exactly as they are and the "never switches branches" rule is untouched.
    Telling unborn from born takes `rev-parse --verify HEAD` -- on an unborn
    branch `symbolic-ref --quiet --short HEAD` SUCCEEDS and prints `main`, so
    the "HEAD is not a symbolic ref" test this used to hang off could never
    fire here, and every snapshot went to `main` instead.
    """
    root = tmp_path / "vault"
    root.mkdir()
    (root / "note.md").write_text("hello\n", encoding="utf-8")
    _git("init", "-q", "-b", "main", str(root), GIT_CONFIG_GLOBAL=str(tmp_path / "gitconfig"))

    result = _run("snapshot.sh", root, SNAPSHOT_BRANCH="snapshot/testhost")

    assert result.returncode == 0, result.stdout + result.stderr
    assert re.search(r"committed \S+ on snapshot/testhost", result.stdout), result.stdout
    assert _git("symbolic-ref", "--short", "HEAD", cwd=root).stdout.strip() == "snapshot/testhost"


def test_a_branch_that_already_has_commits_is_never_switched_away_from(tmp_path: Path) -> None:
    """The other half of the same decision. Once a commit exists, pointing HEAD
    elsewhere would leave the index and the live vault disagreeing with the
    branch they are on, and the next `git add -A` would write that disagreement
    into history -- so a mismatch is only ever REPORTED. Adopting the expected
    name here is exactly the branch-switching the script's header rules out."""
    root = tmp_path / "vault"
    root.mkdir()
    (root / "note.md").write_text("hello\n", encoding="utf-8")
    _git("init", "-q", "-b", "main", str(root), GIT_CONFIG_GLOBAL=str(tmp_path / "gitconfig"))
    _git("-C", str(root), "add", "-A", GIT_CONFIG_GLOBAL=str(tmp_path / "gitconfig"))
    _git(
        "-C",
        str(root),
        "-c",
        "user.name=t",
        "-c",
        "user.email=t@example.invalid",
        "commit",
        "-qm",
        "first",
        GIT_CONFIG_GLOBAL=str(tmp_path / "gitconfig"),
    )
    (root / "note.md").write_text("hello again\n", encoding="utf-8")

    result = _run("snapshot.sh", root, SNAPSHOT_BRANCH="snapshot/testhost")

    assert result.returncode == 0, result.stdout + result.stderr
    assert "NOTE: on branch 'main', expected 'snapshot/testhost'" in result.stdout, result.stdout
    assert _git("symbolic-ref", "--short", "HEAD", cwd=root).stdout.strip() == "main"
