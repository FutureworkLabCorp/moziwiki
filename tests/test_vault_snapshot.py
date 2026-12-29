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

import contextlib
import json
import os
import re
import shutil
import subprocess
import time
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

    from moziwiki.snapshot_status import read_snapshot_status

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


def test_the_restore_proof_passes_on_a_vault_this_tool_set_up(vault: Path) -> None:
    """The other side of the test below: the second, opposite enumeration must
    not fire on a vault whose only excluded paths are the ones
    `vault.gitignore` declares (the status file, Obsidian's window state,
    `.DS_Store`), or the weekly proof cries wolf on every correct install."""
    (vault / ".obsidian").mkdir()
    (vault / ".obsidian" / "workspace.json").write_text("{}\n", encoding="utf-8")
    (vault / ".DS_Store").write_bytes(b"\x00")

    result = _run("snapshot.sh", vault, VERIFY_EVERY_DAYS="7")

    assert result.returncode == 0, result.stdout + result.stderr
    assert "restore verified:" in result.stdout, result.stdout
    assert "in NO snapshot" not in result.stdout, result.stdout


def test_the_restore_proof_fails_when_vault_content_is_in_no_snapshot(tmp_path: Path) -> None:
    """Absence is the one failure the byte comparison is structurally blind to.

    Every other clause of `run_verify` enumerates the CLONE, so a file that is
    in the vault and in no commit anywhere cannot appear in any of them --
    "byte comparison catches what nobody predicted" was never true of it.

    The route in is real and documented: `init-vault-repo.sh` deliberately
    leaves a pre-existing `.gitignore` alone (it only prints a NOTE), so a
    vault that already hid `attachments/` before it was ever a snapshot repo
    hides it forever. Measured before the fix: `restore verified: 4 files
    byte-identical`, with `attachments/report.md` in no commit and the wiki's
    banner reading `ok`.
    """
    root = tmp_path / "vault"
    (root / ".srcs").mkdir(parents=True)
    (root / "note.md").write_text("hello\n", encoding="utf-8")
    (root / ".srcs" / "note.md.srcs").write_text("history\n", encoding="utf-8")
    (root / ".gitignore").write_text("attachments/\n", encoding="utf-8")

    init = subprocess.run(  # noqa: S603 -- fixed argv, no shell
        ["/bin/bash", str(TOOL_DIR / "init-vault-repo.sh"), str(root), str(tmp_path / "vault.git")],
        capture_output=True,
        text=True,
        timeout=120,
        env={**os.environ, "GIT_CONFIG_GLOBAL": str(tmp_path / "gitconfig")},
    )
    assert init.returncode == 0, init.stdout + init.stderr
    assert "already exists and differs -- leaving it alone" in init.stdout, init.stdout

    (root / "attachments").mkdir()
    (root / "attachments" / "report.md").write_text("IRREPLACEABLE\n", encoding="utf-8")

    result = _run("snapshot.sh", root, VERIFY_EVERY_DAYS="7")

    assert result.returncode == 0, "the snapshot itself succeeded -- verification is not allowed to fail it"
    assert "RESTORE VERIFICATION FAILED" in result.stdout, result.stdout
    assert "1 vault file(s) are in NO snapshot" in result.stdout, result.stdout
    assert "attachments/report.md" in result.stdout, result.stdout


def test_a_zero_padded_threshold_is_read_in_base_ten_and_not_as_octal(vault: Path) -> None:
    """`$(( ))` reads a leading zero as OCTAL, and the size guard is the one
    place a bash arithmetic expansion touches an operator's value.

    Measured on a 381.5 MiB vault before the fix: `SIZE_WARN_MB=0500` warned at
    320 MiB -- 120 MiB early -- and printed `over the 0500 MiB mark`, so the
    number the guard compared against and the number it reported to a person
    were different. That is the wrong-unit shape one file over from
    `office.py`, and it fails toward warning about the wrong thing.
    """
    (vault / "big.md").write_text("x" * 9_500_000, encoding="utf-8")  # ~9.1 MiB

    # Octal 010 is 8, decimal 010 is 10. A ~9 MiB vault is between them, so this
    # run warns if and only if the value was read as octal.
    padded = _run("snapshot.sh", vault, SIZE_WARN_MB="010")
    assert "over the" not in padded.stdout, padded.stdout

    (vault / "big.md").write_text("x" * 13_000_000, encoding="utf-8")  # ~12.4 MiB
    over = _run("snapshot.sh", vault, SIZE_WARN_MB="010")
    assert "over the 10 MiB mark" in over.stdout, "and it reports the number it actually used"


def test_a_zero_padded_threshold_that_is_not_legal_octal_still_guards(vault: Path) -> None:
    """The louder half of the same defect, which was still silent where it
    counts: `0800` is not a legal octal literal, so `$((SIZE_WARN_MB * 1024))`
    printed `value too great for base` to stderr, the `[ ]` around it returned
    non-zero, and NO warning could ever be emitted at any vault size."""
    (vault / "big.md").write_text("x" * 2_000_000, encoding="utf-8")

    result = _run("snapshot.sh", vault, SIZE_WARN_MB="0800")

    assert "value too great for base" not in result.stderr, result.stderr
    assert "over the" not in result.stdout, "2 MiB is under 800 MiB"

    (vault / "big.md").write_text("x" * 2_000_000, encoding="utf-8")
    live = _run("snapshot.sh", vault, SIZE_WARN_MB="01")
    assert "over the 1 MiB mark" in live.stdout, "and the guard is live, not merely quiet"


def test_a_threshold_wider_than_nine_digits_is_refused_instead_of_wrapping(vault: Path) -> None:
    """bash arithmetic is 64-bit and wraps in silence: `99999999999999999999`
    became 7766279631452241919 and the vault could never be over the mark
    again. Nine digits is the bound -- 999999999 MiB is a petabyte of vault and
    `* 1024` still fits -- and both of its sides are written out here rather
    than derived, because a test that recomputes the bound cannot see it move.
    """
    (vault / "big.md").write_text("x" * 2_000_000, encoding="utf-8")

    accepted = _run("snapshot.sh", vault, SIZE_WARN_MB="999999999")
    refused = _run("snapshot.sh", vault, SIZE_WARN_MB="1000000000")
    wrapped = _run("snapshot.sh", vault, SIZE_WARN_MB="99999999999999999999")

    assert "999999999" not in accepted.stdout, "nine digits is accepted in silence"
    assert "SIZE_WARN_MB='1000000000' has more than 9 digits -- falling back to 500" in refused.stdout
    assert "has more than 9 digits -- falling back to 500" in wrapped.stdout


def test_a_zero_padded_verify_interval_still_means_off(vault: Path) -> None:
    """`VERIFY_EVERY_DAYS=00` is the same class one setting over: all digits, so
    it passed validation; not the string `0`, so it never matched the test that
    means "off"; and `int("00")` made `age.days >= 0` true forever, so "off"
    ran a full clone and byte-compare on every 15-minute tick."""
    result = _run("snapshot.sh", vault, VERIFY_EVERY_DAYS="00")

    assert result.returncode == 0, result.stdout + result.stderr
    assert "verifying that this backup restores" not in result.stdout, result.stdout


def test_a_wiki_that_answers_with_an_error_is_not_filed_as_no_response(vault: Path) -> None:
    """ "Nothing is listening" and "the wiki answered 500" are opposite
    diagnoses, and `curl -f` fails identically on both.

    `$summary` is not only logged: it is the body of every snapshot commit, so
    filing an erroring wiki under the phrase that names the normal
    Obsidian-only case wrote the misdiagnosis permanently into the backup --
    while the state the reconcile-first ordering exists to prevent (a live
    `.md` no `.srcs` records) was exactly the state that snapshot froze.
    """
    import http.server
    import threading

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802 -- BaseHTTPRequestHandler's own spelling
            self.send_response(500)
            self.end_headers()
            self.wfile.write(b"{}")

        def log_message(self, *args: object) -> None:
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        (vault / "note.md").write_text("edited out of band\n", encoding="utf-8")
        result = _run("snapshot.sh", vault, WIKI_URL=f"http://127.0.0.1:{server.server_port}")
    finally:
        server.shutdown()

    assert result.returncode == 0, result.stdout + result.stderr
    assert "no response from" not in result.stdout, result.stdout
    assert "reconcile: FAILED" in result.stdout, result.stdout
    assert "out-of-band edits are NOT in history" in result.stdout, result.stdout
    body = _git("-C", str(vault), "log", "-1", "--format=%B").stdout
    assert "reconcile: FAILED" in body, body
    assert "no response from" not in body, "and the commit does not carry the wrong diagnosis either"


@pytest.mark.parametrize(
    ("directory", "why"),
    [
        ("R&D", "`&` in a sed replacement means 'the text that matched'"),
        ("a<b", "`<` is XML markup in the plist's own text nodes"),
        ("a|b", "`|` ended sed's own s/// command"),
    ],
)
def test_the_plist_names_a_script_that_exists_whatever_the_checkout_is_called(
    tmp_path: Path, directory: str, why: str
) -> None:
    """The installer's paths come off the filesystem, and a path may contain
    any of these.

    Only the first was silent, which makes it the dangerous one: measured, a
    checkout under `R&D/` produced `.../R__SCRIPT__D/.../snapshot.sh` in a
    plist that is still valid XML, `launchctl bootstrap` accepted it, the
    script printed `installed`, and launchd ran a nonexistent path every 15
    minutes, exiting 127 forever -- reproducing the very accident whose
    documented recovery is to re-run this script.
    """
    import plistlib

    checkout = tmp_path / directory / "simplercs-wiki" / "tools"
    checkout.mkdir(parents=True)
    shutil.copytree(TOOL_DIR, checkout / "vault-snapshot")
    home = tmp_path / "home"
    home.mkdir()
    stub_bin = tmp_path / "bin"
    stub_bin.mkdir()
    (stub_bin / "launchctl").write_text("#!/bin/bash\nexit 0\n", encoding="utf-8")
    (stub_bin / "launchctl").chmod(0o755)

    result = subprocess.run(  # noqa: S603 -- fixed argv, no shell
        ["/bin/bash", str(checkout / "vault-snapshot" / "install-launchd.sh")],
        capture_output=True,
        text=True,
        timeout=120,
        env={**os.environ, "HOME": str(home), "PATH": f"{stub_bin}:{os.environ['PATH']}"},
    )

    assert result.returncode == 0, result.stdout + result.stderr
    plist = home / "Library" / "LaunchAgents" / "com.futureworklab.simplercs-wiki.vault-snapshot.plist"
    parsed = plistlib.loads(plist.read_bytes())
    named = Path(parsed["ProgramArguments"][1])
    assert named == checkout / "vault-snapshot" / "snapshot.sh", why
    assert named.is_file(), "the timer would exit 127 every 15 minutes and say nothing"


def _lock_dir(vault: Path, tmpdir: Path) -> Path:
    """The lock the script will take for `vault` -- same derivation it uses."""
    gitdir = _git("-C", str(vault), "rev-parse", "--absolute-git-dir").stdout.strip()
    cksum = subprocess.run(  # noqa: S603 -- fixed argv, no shell
        ["cksum"],  # noqa: S607 -- via $PATH on purpose, same as test_main.py
        input=gitdir,
        capture_output=True,
        text=True,
        check=True,
        timeout=60,
    ).stdout.split()[0]
    return tmpdir / f"simplercs-wiki-vault-snapshot.{cksum}.lock"


def test_a_subdirectory_the_timer_cannot_read_is_reported_not_silently_skipped(vault: Path) -> None:
    """`git add -A` EXITS 0 on a directory it cannot open.

    It prints `warning: could not open directory 'attachments/'` and stages
    everything else, and that warning was captured into `$add_error` and --
    because the command SUCCEEDED -- dropped. Nothing downstream can see the
    hole: `diff --cached --quiet` says nothing changed, `du` under-reports for
    the same reason, and BOTH of `run_verify`'s enumerations are blind (one
    walks the clone by construction, the other cannot open the directory
    either). Measured before the fix: `restore verified: 4 files
    byte-identical and nothing in the vault outside them`, `last_error` null,
    banner `ok`, with an irreplaceable file in no snapshot anywhere.
    """
    if os.geteuid() == 0:
        pytest.skip("root can read a 000 directory, so there is nothing to warn about")
    (vault / "attachments").mkdir()
    (vault / "attachments" / "notes.md").write_text("IRREPLACEABLE\n", encoding="utf-8")
    (vault / "attachments").chmod(0o000)
    try:
        result = _run("snapshot.sh", vault, VERIFY_EVERY_DAYS="7")
    finally:
        (vault / "attachments").chmod(0o755)

    assert "git add did not stage everything" in result.stdout, result.stdout
    assert "attachments" in result.stdout, "and it names the directory git could not open"
    status = json.loads((vault / ".vault-snapshot-status.json").read_text(encoding="utf-8"))
    assert status["last_error"], "the only channel the wiki's banner reads"
    assert status["consecutive_failures"] == 1


def test_a_copied_vault_is_refused_instead_of_committing_into_the_original(tmp_path: Path, vault: Path) -> None:
    """`cp -R` does NOT break the `.git` pointer, and both docs said it did.

    `git init --separate-git-dir` writes no `core.worktree`, so the worktree is
    wherever the discovered `.git` FILE lives: a copy resolves to
    `--show-toplevel` = the copy and `--absolute-git-dir` = the ORIGINAL's
    repository. `vault_owns_repo()` -- the guard built to catch "this vault is
    not its own repository" -- therefore passed. Measured before the fix: the
    copy committed `COPY-EDITED` onto the original's branch, the original's
    next tick committed a full revert, and the two vaults' `lock_key` values
    were identical, so the per-vault lock was one shared lock.
    """
    _run("snapshot.sh", vault)
    copy = tmp_path / "vault-copy"
    shutil.copytree(vault, copy, symlinks=True)
    (copy / "note.md").write_text("COPY-EDITED\n", encoding="utf-8")

    result = _run("snapshot.sh", copy)

    assert result.returncode != 0, result.stdout
    assert "belongs to" in result.stdout, result.stdout
    assert "vaultsnapshot.vault" in result.stdout, "and it names the one-line fix for a MOVED vault"
    assert _git("-C", str(vault), "show", "HEAD:note.md").stdout == "hello\n", (
        "the original's history is untouched by the copy"
    )


def test_a_second_vault_is_refused_the_first_vault_s_repository(tmp_path: Path, vault: Path) -> None:
    """The other route to one repository with two vaults: `GIT_DIR` defaults to
    a CONSTANT, so the one-argument form the README advertises re-inits the
    first vault's repository and repoints it at the second."""
    second = tmp_path / "second-vault"
    (second / ".srcs").mkdir(parents=True)
    (second / "note.md").write_text("second\n", encoding="utf-8")

    result = subprocess.run(  # noqa: S603 -- fixed argv, no shell
        ["/bin/bash", str(TOOL_DIR / "init-vault-repo.sh"), str(second), str(tmp_path / "vault.git")],
        capture_output=True,
        text=True,
        timeout=120,
        env={**os.environ, "GIT_CONFIG_GLOBAL": str(tmp_path / "gitconfig")},
    )

    assert result.returncode != 0, result.stdout + result.stderr
    assert "is already the snapshot repository for" in result.stderr, result.stderr
    assert _git("-C", str(vault), "rev-parse", "--show-toplevel").stdout.strip().endswith("vault"), (
        "and the first vault still owns it"
    )


def test_gits_own_refusal_is_reported_instead_of_not_a_git_repo(vault: Path) -> None:
    """ "Not initialised" and "git refuses to open it" are opposite diagnoses,
    and `2>/dev/null` on both `rev-parse` calls made them one.

    A vault chowned for the container (`sudo chown -R 10001:10001 wiki_data`,
    which `compose.yaml` instructs) with the timer running as the deploy user
    hits `fatal: detected dubious ownership`, which prints its own one-line
    fix. That was answered with `not a git repo (run ./init-vault-repo.sh)` --
    false, and the string that reaches `last_error` and the wiki's banner.
    Following it re-inits with the DEFAULT `GIT_DIR`, which MOVES the snapshot
    repository away from every path the operator recorded.
    """
    # Asked of git DIRECTLY, never of the script: the whole defect is that the
    # script swallowed this, so a skip conditioned on the script's own output
    # would skip precisely when the test is needed.
    raw = subprocess.run(  # noqa: S603 -- fixed argv, no shell
        ["git", "-C", str(vault), "rev-parse", "--show-toplevel"],  # noqa: S607 -- via $PATH, as elsewhere here
        capture_output=True,
        text=True,
        timeout=60,
        env={**os.environ, "GIT_TEST_ASSUME_DIFFERENT_OWNER": "1"},
    )
    if "dubious ownership" not in raw.stderr:
        pytest.skip("this git does not honour GIT_TEST_ASSUME_DIFFERENT_OWNER")

    result = _run("snapshot.sh", vault, GIT_TEST_ASSUME_DIFFERENT_OWNER="1")

    assert result.returncode != 0
    assert "not a git repo" not in result.stdout, result.stdout
    assert "dubious ownership" in result.stdout, result.stdout
    assert "safe.directory" in result.stdout, "git's own fix survives to the operator"
    status = json.loads((vault / ".vault-snapshot-status.json").read_text(encoding="utf-8"))
    assert "dubious ownership" in status["last_error"], status["last_error"]


def test_a_stale_lock_that_cannot_be_broken_is_reported_not_exited_from_quietly(tmp_path: Path, vault: Path) -> None:
    """The stale-lock breaker's own failure was the wedge it exists to prevent.

    `rm -rf "$LOCK_DIR"` had no `||` and its status was never examined; the
    `mkdir` after it exited 0 with SKIP_STATUS -- no log line of its own and NO
    STATUS FILE AT ALL, which `read_snapshot_status()` deliberately reports as
    `absent` / "No vault snapshot configured." with no banner. An installed,
    permanently wedged tool read exactly like a tool nobody installed.
    """
    if os.geteuid() == 0:
        pytest.skip("root can remove a lock in a read-only directory")
    tmpdir = tmp_path / "tmp"
    tmpdir.mkdir()
    lock = _lock_dir(vault, tmpdir)
    lock.mkdir()
    (lock / "pid").write_text("999999\n", encoding="utf-8")  # a pid nothing owns
    tmpdir.chmod(0o555)  # so `rm -rf` cannot unlink the directory entry
    try:
        result = _run("snapshot.sh", vault, TMPDIR=str(tmpdir))
    finally:
        tmpdir.chmod(0o755)

    assert result.returncode != 0, result.stdout
    assert "could not break the stale lock" in result.stdout, result.stdout
    assert "backups are STOPPED" in result.stdout, result.stdout
    status = json.loads((vault / ".vault-snapshot-status.json").read_text(encoding="utf-8"))
    assert "could not break the stale lock" in status["last_error"], status


def test_a_run_broken_out_of_does_not_delete_the_newer_runs_lock(tmp_path: Path, vault: Path) -> None:
    """`on_exit` removed `$LOCK_DIR` whenever `HELD_LOCK` was set, without
    asking whether the lock was still this run's.

    The age gate can legitimately hand the lock to a NEWER run while this one
    is alive -- it fires on mtime and is consulted precisely when `kill -0`
    said the pid IS alive -- and the older run then deleted its successor's
    lock on the way out, leaving the following tick free to start a third
    concurrent run. Simulated here by taking the lock the way the breaker
    does, while a real run holds it.
    """
    import http.server
    import threading

    class Slow(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802 -- BaseHTTPRequestHandler's own spelling
            time.sleep(3)
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"scanned": 0, "captured": [], "skipped": [], "failed": []}')

        def log_message(self, *args: object) -> None:
            pass

    tmpdir = tmp_path / "tmp"
    tmpdir.mkdir()
    lock = _lock_dir(vault, tmpdir)
    server = http.server.HTTPServer(("127.0.0.1", 0), Slow)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    running = subprocess.Popen(  # noqa: S603 -- fixed argv, no shell
        ["/bin/bash", str(TOOL_DIR / "snapshot.sh")],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        env={
            **os.environ,
            "VAULT_ROOT": str(vault),
            "TMPDIR": str(tmpdir),
            "VERIFY_EVERY_DAYS": "0",
            "WIKI_URL": f"http://127.0.0.1:{server.server_port}",
        },
    )
    try:
        deadline = time.monotonic() + 10
        while not (lock / "pid").exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert (lock / "pid").exists(), "the run never took its lock"

        # What the stale-lock breaker does to a run it judges wreckage.
        shutil.rmtree(lock)
        lock.mkdir()
        (lock / "pid").write_text("999999", encoding="utf-8")

        running.wait(timeout=60)
    finally:
        server.shutdown()
        if running.poll() is None:
            running.kill()

    assert lock.is_dir(), "the older run deleted the lock the newer run holds"
    assert (lock / "pid").read_text(encoding="utf-8") == "999999"


def test_a_missing_curl_is_not_filed_as_the_wiki_not_responding(tmp_path: Path, vault: Path) -> None:
    """A third case the reconcile block did not separate.

    `curl` absent from PATH exits 127, which left `$summary` at its initial
    value -- `reconcile: skipped (no response from <WIKI_URL>)`, a positive
    claim about the SERVER -- and `$summary` is the body of every snapshot
    commit, which `git -C wiki_data log` is documented as the record of what
    was snapshotted when. Reconcile never runs in that state, so out-of-band
    edits never reach history, while the log, the commit and the status file
    all blame a wiki that is up and serving.
    """
    stub = tmp_path / "bin"
    stub.mkdir()
    for entry in os.environ["PATH"].split(os.pathsep):
        directory = Path(entry)
        if not directory.is_dir():
            continue
        for found in directory.iterdir():
            if found.name == "curl":
                continue
            with contextlib.suppress(OSError):
                (stub / found.name).symlink_to(found)
    assert not (stub / "curl").exists(), "the point of the stub PATH"

    result = _run("snapshot.sh", vault, PATH=str(stub), WIKI_URL="http://127.0.0.1:8000")

    assert result.returncode == 0, result.stdout + result.stderr
    assert "curl is not on PATH" in result.stdout, result.stdout
    assert "no response from" not in result.stdout, result.stdout
    body = _git("-C", str(vault), "log", "-1", "--format=%B").stdout
    assert "curl is not on PATH" in body, body
    assert "no response from" not in body, "and the commit does not carry the wrong diagnosis either"


def test_a_failing_restore_proof_retries_three_times_and_then_waits_for_the_schedule(tmp_path: Path) -> None:
    """A failed proof left `last_verified` untouched and `verify_due()` read
    only that field, so the proof stayed due forever: a full `git clone` plus a
    byte-for-byte read of every tracked file on both sides, every 15 minutes,
    while the log line asserted `(every 7d)` on each of the 96 daily runs. The
    state that reaches it is documented as permanent (a pre-existing
    `.gitignore` hiding `attachments/`, pinned by the test above).

    Three retries, written out rather than derived from the script's own
    constant: one scheduled attempt plus exactly three prompt retries verify,
    and the fifth tick is silent.
    """
    root = tmp_path / "vault"
    (root / ".srcs").mkdir(parents=True)
    (root / "note.md").write_text("hello\n", encoding="utf-8")
    (root / ".srcs" / "note.md.srcs").write_text("history\n", encoding="utf-8")
    (root / ".gitignore").write_text("attachments/\n", encoding="utf-8")
    init = subprocess.run(  # noqa: S603 -- fixed argv, no shell
        ["/bin/bash", str(TOOL_DIR / "init-vault-repo.sh"), str(root), str(tmp_path / "vault.git")],
        capture_output=True,
        text=True,
        timeout=120,
        env={**os.environ, "GIT_CONFIG_GLOBAL": str(tmp_path / "gitconfig")},
    )
    assert init.returncode == 0, init.stdout + init.stderr
    (root / "attachments").mkdir()
    (root / "attachments" / "report.md").write_text("IRREPLACEABLE\n", encoding="utf-8")

    verified = [
        "verifying that this backup restores" in _run("snapshot.sh", root, VERIFY_EVERY_DAYS="7").stdout
        for _ in range(6)
    ]

    assert verified == [True, True, True, True, False, False], verified
    status = json.loads((root / ".vault-snapshot-status.json").read_text(encoding="utf-8"))
    assert status["last_verified"] is None, "it never succeeded, and that stays true"
    assert status["last_verify_attempt"], "but the tool records that it LOOKED, which is the clock"


def _status(vault: Path) -> dict[str, object]:
    return json.loads((vault / ".vault-snapshot-status.json").read_text(encoding="utf-8"))


def _alarming(vault: Path) -> bool:
    from moziwiki.snapshot_status import read_snapshot_status

    return read_snapshot_status(vault, stale_after_hours=24).alarming


def test_losing_every_page_is_recorded_as_a_failure(vault: Path) -> None:
    """The deletion direction had no floor under it at all.

    `git add -A` on a vault somebody emptied is an ordinary, successful add:
    the removal is staged, committed, pushed, and every guard downstream
    agrees. Measured on a throwaway vault before the fix -- `committed` on the
    branch, `restore verified: 2 files byte-identical and nothing in the vault
    outside them` (the two being the files `init-vault-repo.sh` plants),
    `last_error: null`, banner `ok`. The pages are still in the
    snapshot repo one commit back; what stopped existing is anyone being told,
    and the next tick makes the empty tree the thing being preserved.

    The run itself still succeeds and still pushes. What the vault says is what
    gets replicated -- a backup that argues with the vault has become a sync
    channel -- so this is a WARNING and an entry in the one field the wiki's
    banner reads, not a refusal.
    """
    _run("snapshot.sh", vault)
    (vault / "note.md").unlink()

    result = _run("snapshot.sh", vault)

    assert result.returncode == 0, result.stdout + result.stderr
    assert "committed" in result.stdout, "the removal is still replicated"
    assert "the snapshot holds NO page" in result.stdout, result.stdout
    assert _status(vault)["last_error"], "the only channel the wiki's banner reads"
    assert _alarming(vault)


def test_a_vault_named_in_the_wikis_own_language_is_guarded_too(vault: Path) -> None:
    """`git ls-tree` QUOTES a path with any byte outside ASCII, and the last
    character of `"\\355\\232\\214...md"` is the closing quote -- so a `.md$`
    test does not match it and the count comes back 0 for a vault full of
    pages.

    That is not a rounding error on a wiki written in Korean. Measured on the
    live vault: 112 paths counted quoted, 113 with `-z` (the page that drops
    out is `첨부 미리보기 샘플.md`). Without the flag this floor is
    simultaneously useless -- an emptied vault counts the same as a full one --
    and a liar, which is the test below.
    """
    (vault / "note.md").unlink()
    (vault / "회의록.md").write_text("# 회의록\n", encoding="utf-8")
    (vault / "설계문서.md").write_text("# 설계문서\n", encoding="utf-8")
    _run("snapshot.sh", vault)

    (vault / "회의록.md").unlink()
    (vault / "설계문서.md").unlink()
    result = _run("snapshot.sh", vault)

    assert result.returncode == 0, result.stdout + result.stderr
    assert "the snapshot holds NO page -- the commit before it held 2" in result.stdout, result.stdout
    assert _alarming(vault)


def test_deleting_one_page_from_a_vault_of_non_ascii_pages_is_not_an_alarm(vault: Path) -> None:
    """The other half of the same flag, and the reason it has to be measured
    rather than reasoned about.

    A quoting-blind count reads this vault as holding exactly one page -- the
    ASCII one -- so deleting that one page takes it from 1 to 0 and raises the
    alarm on a vault that still has two. A false alarm here spends the banner
    budget §9.6 is deliberate about, and it spends it on the deployment whose
    pages are all named this way.
    """
    (vault / "회의록.md").write_text("# 회의록\n", encoding="utf-8")
    (vault / "설계문서.md").write_text("# 설계문서\n", encoding="utf-8")
    _run("snapshot.sh", vault)

    (vault / "note.md").unlink()
    result = _run("snapshot.sh", vault, VERIFY_EVERY_DAYS="7")

    assert result.returncode == 0, result.stdout + result.stderr
    assert "holds NO page" not in result.stdout, result.stdout
    assert "RESTORE VERIFICATION FAILED" not in result.stdout, result.stdout
    assert _status(vault)["last_error"] is None, _status(vault)
    assert not _alarming(vault)


def test_an_emptied_vault_stays_red_on_the_ticks_that_follow(vault: Path) -> None:
    """A condition that reports itself once and then goes quiet is worse than
    one that never reported: the banner clears while the vault is still empty.

    Nothing is remembered to prevent that. Both counts are read from git, and
    an emptied vault does not change on its own -- so the next tick commits
    nothing, HEAD stays exactly where it is, and the same question gets the
    same answer for as long as the state lasts.
    """
    _run("snapshot.sh", vault)
    (vault / "note.md").unlink()
    _run("snapshot.sh", vault)
    first = _status(vault)["consecutive_failures"]

    later = _run("snapshot.sh", vault)

    assert "nothing changed since the last snapshot" in later.stdout, later.stdout
    assert "the snapshot holds NO page" in later.stdout, "and it says so again anyway"
    assert isinstance(first, int)
    assert _status(vault)["consecutive_failures"] > first, "a tick that fixed nothing is not a recovery"
    assert _alarming(vault)


def test_putting_the_pages_back_clears_it(vault: Path) -> None:
    """And it clears itself, for the same reason it sticks: nothing remembers
    that it fired, so the tick after a restore reads a HEAD with pages in it
    and has nothing to say."""
    _run("snapshot.sh", vault)
    (vault / "note.md").unlink()
    _run("snapshot.sh", vault)
    assert _alarming(vault)

    _git("-C", str(vault), "checkout", "HEAD~1", "--", ".")
    result = _run("snapshot.sh", vault)

    assert "holds NO page" not in result.stdout, result.stdout
    assert _status(vault)["last_error"] is None, _status(vault)
    assert not _alarming(vault)


def test_a_vault_that_never_held_a_page_is_quiet(tmp_path: Path) -> None:
    """A fresh install has no page and has lost nothing, and the two must not
    read alike.

    The parent commit is what separates them: an unborn parent counts zero, so
    "held pages, holds none" is false on the first commit of a new repository
    and stays false while it is still empty. Without that condition every
    correct install would announce a lost vault before its first page was
    written -- and both the commit-time check and the weekly restore proof
    would say it.
    """
    root = tmp_path / "vault"
    root.mkdir()
    init = subprocess.run(  # noqa: S603 -- fixed argv, no shell
        ["/bin/bash", str(TOOL_DIR / "init-vault-repo.sh"), str(root), str(tmp_path / "vault.git")],
        capture_output=True,
        text=True,
        timeout=120,
        env={**os.environ, "GIT_CONFIG_GLOBAL": str(tmp_path / "gitconfig")},
    )
    assert init.returncode == 0, init.stdout + init.stderr

    first = _run("snapshot.sh", root, VERIFY_EVERY_DAYS="7")
    second = _run("snapshot.sh", root, VERIFY_EVERY_DAYS="7")

    assert first.returncode == 0, first.stdout + first.stderr
    assert "holds NO page" not in first.stdout, first.stdout
    assert "produces no page" not in first.stdout, first.stdout
    assert "RESTORE VERIFICATION FAILED" not in first.stdout, first.stdout
    assert "holds NO page" not in second.stdout, second.stdout
    assert _status(root)["last_error"] is None, _status(root)
    assert not _alarming(root)


def test_renaming_every_page_at_once_is_not_an_alarm(vault: Path) -> None:
    """Why the floor is an absolute zero and not a proportion.

    A proportional one would have fired on the 106-page import and fires on
    every namespace reorganisation -- moving the whole vault under one folder
    is a supported edit, not a loss, and the count it produces is unchanged.
    """
    (vault / "second.md").write_text("second\n", encoding="utf-8")
    _run("snapshot.sh", vault)

    archive = vault / "archive"
    archive.mkdir()
    for page in ("note.md", "second.md"):
        (vault / page).rename(archive / page)

    result = _run("snapshot.sh", vault, VERIFY_EVERY_DAYS="7")

    assert result.returncode == 0, result.stdout + result.stderr
    assert "holds NO page" not in result.stdout, result.stdout
    assert "restore verified:" in result.stdout, result.stdout
    assert not _alarming(vault)


def test_the_restore_proof_is_not_satisfied_by_the_files_init_planted(vault: Path) -> None:
    """`clone contains no tracked files` is a weaker claim than it reads as.

    `init-vault-repo.sh` plants `.gitattributes` and `.gitignore` in the vault
    itself, so a snapshot of a vault with no page left still clones into those
    two plus whatever `.srcs` is left behind -- and the byte comparison then
    finds every one of them byte-identical and reports success. Measured before
    the fix, on exactly this vault: `restore verified: 3 files byte-identical
    and nothing in the vault outside them`, `last_error: null`. The proof exists
    to say that a restore gives back the wiki, and a wiki is its pages.
    """
    _run("snapshot.sh", vault)
    (vault / "note.md").unlink()

    result = _run("snapshot.sh", vault, VERIFY_EVERY_DAYS="7")

    assert result.returncode == 0, "verification is not allowed to fail the snapshot"
    assert "restore verified:" not in result.stdout, result.stdout
    assert "RESTORE VERIFICATION FAILED" in result.stdout, result.stdout
    assert "produces no page" in result.stdout, result.stdout
