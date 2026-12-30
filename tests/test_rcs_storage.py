"""`RcsFileStorage` with both of its engines, and `scripts/export_rcs.py`.

The `rcs` cases need GNU RCS and are skipped without it.
"""

import os
import random
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError
from simple_rcs.simple_rcs import SimpleRCSCorruptionError
from tests.test_git_storage import git

from export_rcs import export, main
from moziwiki.config import Settings
from moziwiki.dependencies import _local_storage, get_storage
from moziwiki.main import app
from moziwiki.storage.exceptions import (
    InvalidPagePathError,
    PageConflictError,
    PageNotFoundError,
    StorageAccessError,
    StorageCorruptionError,
    StorageMisconfiguredError,
    VersionNotFoundError,
)
from moziwiki.storage.git import GitFileStorage
from moziwiki.storage.local import LocalFileStorage
from moziwiki.storage.rcs import GnuRcs, RcsFileStorage, RcsLite, _parse, append_revision

needs_gnu_rcs = pytest.mark.skipif(not GnuRcs.is_installed(), reason="GNU RCS is not installed")
ENGINES = [RcsLite, pytest.param(GnuRcs, marks=needs_gnu_rcs)]


@pytest.fixture(params=ENGINES)
def engine(request: pytest.FixtureRequest) -> type[RcsLite]:
    return request.param


@pytest.fixture
def root(tmp_path: Path) -> Path:
    path = tmp_path / "wiki"
    path.mkdir()
    return path


@pytest.fixture
def storage(root: Path, engine: type[RcsLite]) -> RcsFileStorage:
    return RcsFileStorage(root, engine)


def rcs_file(root: Path, name: str = "a.md") -> Path:
    return root / "RCS" / f"{name},v"


# -- the storage -----------------------------------------------------------


def test_history_sits_where_the_rcs_commands_look_for_it(storage: RcsFileStorage, root: Path) -> None:
    first = storage.write_page("폴더/결정 로그.md", "하나\n둘\n", author="alice", message="처음 @두 줄\n둘째")
    storage.write_page("폴더/결정 로그.md", "하나\n셋", author="홍길동 <h@example.com>", if_match=first.version)

    assert (root / "폴더/RCS/결정 로그.md,v").is_file()
    assert [(e.version, e.author, e.message) for e in storage.get_history("폴더/결정 로그.md")] == [
        ("1.2", "홍길동 <h@example.com>", ""),
        ("1.1", "alice", "처음 @두 줄\n둘째"),
    ]
    assert storage.get_version("폴더/결정 로그.md", "1.1").content == "하나\n둘\n"
    assert "-둘\n+셋\n" in storage.diff_versions("폴더/결정 로그.md", "1.1", "1.2").diff
    assert storage.list_history_paths() == storage.list_page_paths() == ["폴더/결정 로그.md"]
    assert storage.list_asset_paths() == []


def test_preconditions_and_unknown_versions(storage: RcsFileStorage) -> None:
    storage.write_page("a.md", "x\n", author="a")
    storage.write_page("a.md", "y\n", author="a", if_match="1.1")
    with pytest.raises(PageConflictError):
        storage.write_page("a.md", "z\n", author="a", if_match="1.1")
    for call in (lambda: storage.get_version("a.md", "1.9"), lambda: storage.diff_versions("a.md", "1.1", "1.9")):
        with pytest.raises(VersionNotFoundError):
            call()


def test_an_unchanged_save_and_an_untouched_file_add_no_revision(storage: RcsFileStorage, root: Path) -> None:
    (root / "a.md").write_bytes(b"one\r\ntwo")
    storage.reconcile()
    storage.reconcile()
    storage.write_page("a.md", "one\ntwo", author="a")
    assert len(storage.get_history("a.md")) == 1


def test_an_outside_edit_is_captured_before_a_save(storage: RcsFileStorage, root: Path) -> None:
    storage.write_page("a.md", "x\n", author="a")
    (root / "a.md").write_text("edited in vim\n")
    storage.write_page("a.md", "y\n", author="a")
    assert storage.get_version("a.md", "1.2").content == "edited in vim\n"


def test_delete_recreate_and_move_keep_the_history(storage: RcsFileStorage, root: Path) -> None:
    storage.write_page("sub/a.md", "x\n", author="a")
    storage.delete_page("sub/a.md", author="a")
    assert storage.external_changes().changes == []
    storage.write_page("sub/a.md", "y\n", author="a")
    storage.move_page("sub/a.md", "b.md", author="a")

    assert [e.message for e in storage.get_history("b.md")] == ["", "[deleted]", ""]
    assert [e.message for e in storage.get_history("sub/a.md")] == ["[moved to b.md]"]
    with pytest.raises(PageNotFoundError):
        storage.read_page("sub/a.md")


def test_a_refused_delete_leaves_no_folders_behind(storage: RcsFileStorage, root: Path) -> None:
    with pytest.raises(PageNotFoundError):
        storage.delete_page("never/was/here.md", author="a")
    assert list(root.iterdir()) == []


@pytest.mark.parametrize("path", ["RCS/a.md", "sub/RCS/a.md"])
def test_the_history_folder_is_out_of_reach(storage: RcsFileStorage, path: str) -> None:
    storage.write_page("a.md", "x\n", author="a")
    with pytest.raises(InvalidPagePathError):
        storage.write_page(path, "x\n", author="a")
    with pytest.raises(InvalidPagePathError):
        storage.resolve_readable_path("RCS/a.md,v")


def test_text_simplercs_refuses_is_stored(storage: RcsFileStorage) -> None:
    text = "whoever @admin\nthe last word is ver \n$Id$ $Log$\n"
    storage.write_page("a.md", text, author="whoever @admin", message="whoever @admin")
    storage.write_page("a.md", "x\n", author="a")
    assert storage.get_version("a.md", "1.1").content == text


def test_a_damaged_history_is_an_error_and_not_an_empty_one(storage: RcsFileStorage, root: Path) -> None:
    for text in ("one\n", "two\n", "three\n"):
        storage.write_page("a.md", text, author="a")
    path = rcs_file(root)
    whole = path.read_bytes()
    path.chmod(0o644)
    path.write_bytes(whole[:-20])
    with pytest.raises(StorageCorruptionError):
        storage.get_history("a.md")
    path.write_bytes(whole.replace(b"d1 1", b"d9 1"))
    with pytest.raises(StorageCorruptionError):
        storage.get_version("a.md", "1.1")
    assert storage.read_page("a.md").content == "three\n"


def test_a_damaged_older_revision_stops_a_save(storage: RcsFileStorage, root: Path) -> None:
    for text in ("one\n", "two\n", "three\n"):
        storage.write_page("a.md", text, author="a")
    path = rcs_file(root)
    damaged = path.read_bytes()[:-20]
    path.chmod(0o644)
    path.write_bytes(damaged)
    with pytest.raises(StorageCorruptionError):
        storage.write_page("a.md", "four\n", author="a")
    assert path.read_bytes() == damaged
    assert (root / "a.md").read_text() == "three\n"


def test_saving_waits_for_no_other_rcs_command(storage: RcsFileStorage, root: Path) -> None:
    storage.write_page("a.md", "x\n", author="a")
    before = rcs_file(root).read_bytes()
    lock = rcs_file(root).with_name(",a.md,")  # GNU RCS's own lock
    lock.touch()
    with pytest.raises(StorageAccessError):
        storage.write_page("a.md", "y\n", author="a")
    assert rcs_file(root).read_bytes() == before
    assert (root / "a.md").read_text() == "x\n"
    lock.unlink()
    assert storage.write_page("a.md", "y\n", author="a").version == "1.2"


def test_the_screens_work(storage: RcsFileStorage) -> None:
    app.dependency_overrides[get_storage] = lambda: storage
    try:
        client = TestClient(app)
        client.put("/pages/a.md", json={"content": "하나\n"})
        client.put("/pages/a.md", json={"content": "둘\n"}, headers={"If-Match": '"1.1"'})
        assert 'class="version-badge head">v1.2<' in client.get("/wiki/a").text
        assert "하나" in client.get("/wiki/a/versions/1.1").text
        assert "+둘" in client.get("/wiki/a/history?a=1.1&b=1.2").text
        assert client.get("/assets/RCS/a.md,v").status_code == 400
    finally:
        app.dependency_overrides.clear()


def test_choosing_the_engine(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert _local_storage(str(root), ".srcs", "rcs", "RCS").engine is GnuRcs
    assert _local_storage(str(root), ".srcs", "rcslite", "RCS").engine is RcsLite
    git(root, "init", "--quiet")
    RcsFileStorage(root).write_page("sub/a.md", "x\n", author="a")
    assert _local_storage(str(root), ".srcs", "auto", "RCS").engine is RcsLite

    # Not "no history": another engine would start a second one beside it.
    _local_storage.cache_clear()
    (root / "sub/RCS").chmod(0)
    try:
        with pytest.raises(PermissionError):
            _local_storage(str(root), ".srcs", "auto", "RCS")
    finally:
        (root / "sub/RCS").chmod(0o755)

    monkeypatch.setenv("PATH", "")
    RcsFileStorage(root, RcsLite).check_usable()
    with pytest.raises(StorageMisconfiguredError):
        RcsFileStorage(root, GnuRcs).check_usable()


@pytest.mark.parametrize("folder", [".srcs", "RCS"])
def test_a_history_out_of_reach_does_not_choose_another_engine(root: Path, tmp_path: Path, folder: str) -> None:
    (tmp_path / "mount/history").mkdir(parents=True)
    root.mkdir(exist_ok=True)
    (root / folder).symlink_to(tmp_path / "mount/history")
    git(root, "init", "--quiet")
    (tmp_path / "mount").chmod(0)
    try:
        with pytest.raises(PermissionError):
            _local_storage(str(root), ".srcs", "auto", "RCS")
    finally:
        (tmp_path / "mount").chmod(0o755)


def test_an_rcs_link_that_leads_nowhere_stops_auto_and_a_file_does_not(root: Path, tmp_path: Path) -> None:
    root.mkdir(exist_ok=True)
    (root / "RCS").symlink_to(tmp_path / "not-mounted")
    with pytest.raises(FileNotFoundError):
        _local_storage(str(root), ".srcs", "auto", "RCS")
    (tmp_path / "not-mounted").write_text("a file, not a folder")
    assert type(_local_storage(str(root), ".srcs", "auto", "RCS")) is LocalFileStorage


def test_a_link_to_a_folder_is_no_history(root: Path, storage: RcsFileStorage) -> None:
    storage.write_page("a.md", "x\n", author="a")
    storage.write_page("a.md", "y\n", author="a")
    (root / "RCS" / "b.md,v").symlink_to(root, target_is_directory=True)
    assert storage.list_history_paths() == ["a.md"]


def test_the_history_folder_can_have_another_name(root: Path, engine: type[RcsLite]) -> None:
    storage = RcsFileStorage(root, engine, ".rcs")
    storage.write_page("sub/a.md", "x\n", author="a")
    storage.write_page("sub/a.md", "y\n", author="a")
    storage.write_page("RCS/b.md", "an ordinary folder now\n", author="a")
    assert (root / "sub/.rcs/a.md,v").is_file()
    assert storage.get_version("sub/a.md", "1.1").content == "x\n"
    assert storage.list_history_paths() == storage.list_page_paths() == ["RCS/b.md", "sub/a.md"]
    assert storage.external_changes().changes == []
    with pytest.raises(InvalidPagePathError):
        storage.resolve_readable_path("sub/.rcs/a.md,v")

    assert _local_storage(str(root), ".srcs", "auto", ".rcs").rcs_dir == ".rcs"
    assert type(_local_storage(str(root), ".srcs", "auto", "RCS")) is LocalFileStorage


@pytest.mark.parametrize("name", ["", " ", ".", "..", "a/b", "/abs", "a\nb"])
def test_the_history_folder_is_one_folder(name: str) -> None:
    with pytest.raises(ValidationError, match="rcs_dir"):
        Settings(rcs_dir=name)


# -- the file format -------------------------------------------------------

LINES = [b"", b"a", b"b", b"@", b"@@ x", b"d1 1", b"a1 1", b"x\r", b"\xff", "한글".encode(), b"$Id$", b"text", b"desc"]


@pytest.mark.parametrize("seed", range(20))
def test_every_revision_comes_back_whoever_wrote_it(tmp_path: Path, seed: int) -> None:
    rnd = random.Random(seed)  # noqa: S311
    engines = [RcsLite, GnuRcs] if GnuRcs.is_installed() else [RcsLite]
    path = tmp_path / "a b.md,v"
    texts = []
    for _ in range(6):
        text = b"\n".join(rnd.choices(LINES, k=rnd.randint(0, 12)))
        rnd.choice(engines)(path)._append(text, "a", "")
        texts.append(text)
    for engine in engines:
        assert [engine(path)._text(f"1.{i}") for i in range(1, 7)] == texts


def test_a_moniwiki_file_with_a_branch_and_a_lock(tmp_path: Path) -> None:
    """Fields the wiki does not use are kept when it adds a revision; the lock is not."""
    path = tmp_path / "FrontPage,v"
    path.write_bytes(
        b"head\t1.2;\naccess;\nsymbols\n\tREL:1.1;\nlocks\n\troot:1.2; strict;\ncomment\t@# @;\n\n\n"
        b"1.2\ndate\t2003.08.22.10.00.00;\tauthor root;\tstate Exp;\nbranches;\nnext\t1.1;\n\n"
        b"1.1\ndate\t99.12.31.23.59.59;\tauthor root;\tstate Exp;\nbranches\n\t1.1.1.1;\nnext\t;\n\n"
        b"1.1.1.1\ndate\t2000.01.01.00.00.00;\tauthor root;\tstate Exp;\nbranches;\nnext\t;\n\n\n"
        b"desc\n@FrontPage\n@\n\n\n1.2\nlog\n@10.0.0.1;;wkpark;;second\n@\ntext\n@two\n@\n\n\n"
        b"1.1\nlog\n@*** empty log message ***\n@\ntext\n@d1 1\na1 1\none\n@\n\n\n"
        b"1.1.1.1\nlog\n@b\n@\ntext\n@d1 1\na1 1\nbranch\n@\n"
    )
    rcs = RcsLite(path)
    assert rcs.commit("three", author="a") == "1.3"
    assert [(e["ver"], e["author"], e["log"]) for e in rcs.log()] == [
        ("1.3", "a", ""),
        ("1.2", "wkpark", "second"),
        ("1.1", "root", ""),
    ]
    assert [rcs.checkout(v) for v in ("1.1", "1.2", "1.3")] == ["one\n", "two\n", "three\n"]
    data = path.read_bytes()
    assert b"REL:1.1;" in data and b"branch\n@" in data and b"locks; strict;" in data
    if GnuRcs.is_installed():
        assert GnuRcs(path)._run("co", "-q", "-p1.1.1.1", path).stdout == b"branch\n"


@needs_gnu_rcs
def test_gnu_rcs_takes_over_a_lock_left_by_somebody_else(tmp_path: Path) -> None:
    path = tmp_path / "a.md,v"
    RcsLite(path).commit("x", author="a")
    path.chmod(0o644)
    path.write_bytes(path.read_bytes().replace(b"locks; strict;", b"locks\n\tother:1.1; strict;"))
    assert GnuRcs(path).commit("y", author="a") == "1.2"
    assert b"other" not in path.read_bytes()


@needs_gnu_rcs
def test_a_command_that_takes_too_long_leaves_the_page_savable(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    storage = RcsFileStorage(root, GnuRcs)
    rng = random.Random(3)  # noqa: S311
    slow_to_compare = ["".join(f"{rng.randrange(130)}\n" for _ in range(300_000)) for _ in range(2)]
    storage.write_page("a.md", slow_to_compare[0], author="a")
    with monkeypatch.context() as patch:
        patch.setattr("moziwiki.storage.rcs._COMMAND_TIMEOUT_SECONDS", 0.5)
        with pytest.raises(StorageAccessError):
            storage.write_page("a.md", slow_to_compare[1], author="a")
    assert os.listdir(root / "RCS") == ["a.md,v"]
    assert storage.write_page("a.md", "short\n", author="a").version == "1.2"


@pytest.mark.parametrize("engine", ENGINES)
def test_a_revision_is_never_older_than_the_one_before(tmp_path: Path, engine: type[RcsLite]) -> None:
    path = tmp_path / "a.md,v"
    ahead = datetime.now(UTC).replace(microsecond=0) + timedelta(days=1)
    path.write_bytes(append_revision(b"", b"x\n", author="a", log="", date=ahead))
    engine(path).commit("y", author="a")
    newer, older = engine(path).log()
    assert newer["date"] == older["date"]


@pytest.mark.parametrize("engine", ENGINES)
def test_only_the_newest_revision_holds_back_the_date(tmp_path: Path, engine: type[RcsLite]) -> None:
    path = tmp_path / "a.md,v"
    data = append_revision(b"", b"x\n", author="a", log="", date=datetime(2020, 1, 1, tzinfo=UTC))
    data = append_revision(data, b"y\n", author="a", log="", date=datetime(2021, 1, 1, tzinfo=UTC))
    path.write_bytes(data.replace(b"2020.01.01", b"2099.01.01"))
    engine(path).commit("z", author="a")
    assert not engine(path).log(limit=1)[0]["date"].startswith("2099")


@pytest.mark.parametrize("phrase", [b"", b"note\t@\ndesc\n@@\n@;\n"])
def test_the_newest_revision_is_the_same_read_alone(phrase: bytes) -> None:
    data = b""
    for i in range(4):
        data = append_revision(data, b"text %d\n" % i, author="a", log=f"log {i}\ndesc\n", commitid="c")
    data = data.replace(b"commitid\tc;\n", b"commitid\tc;\n" + phrase)
    assert _parse(data, head_only=True).trunk == _parse(data).trunk[:1]


@pytest.mark.parametrize("data", [b"", b"head", b"head 1.1;\naccess;", b"not an rcs file", b"head 1.1; locks; desc @@"])
def test_what_is_not_an_rcs_file_is_refused(tmp_path: Path, data: bytes) -> None:
    path = tmp_path / "a.md,v"
    path.write_bytes(data)
    with pytest.raises(SimpleRCSCorruptionError):
        RcsLite(path).log()


# -- scripts/export_rcs.py -------------------------------------------------


def test_export_carries_a_git_wiki_over(root: Path, tmp_path: Path) -> None:
    git(root, "init", "--quiet", "--initial-branch=main")
    wiki = GitFileStorage(root)
    wiki.write_page("old name.md", "하나\n둘\n셋\n넷\n", author="홍길동", message="처음\n\n자세한 설명")
    wiki.move_page("old name.md", "sub/a.md", author="bob")
    wiki.write_page("sub/a.md", "하나\n둘\n셋\n다섯\n", author="bob", message="edit")
    wiki.write_page("gone.md", "x\n", author="bob")
    (root / "gone.md").unlink()
    (root / "logo.png").write_bytes(b"\x89PNG\r\n\x00\xff")
    git(root, "add", "--all")
    git(root, "commit", "--quiet", "--message=drop a page")
    before = git(root, "rev-parse", "HEAD") + git(root, "status", "--porcelain")

    target = tmp_path / "out"
    export(root, target)
    assert git(root, "rev-parse", "HEAD") + git(root, "status", "--porcelain") == before
    assert (target / "logo.png").read_bytes() == b"\x89PNG\r\n\x00\xff"

    exported = _local_storage(str(target), ".srcs", "auto", "RCS")
    assert isinstance(exported, RcsFileStorage)
    assert exported.list_page_paths() == wiki.list_page_paths()
    old, new = wiki.get_history("sub/a.md"), exported.get_history("sub/a.md")
    assert [(e.author, e.date) for e in new] == [(e.author, e.date) for e in old]
    assert [e.message for e in new] == ["edit", "[moved to sub/a.md]", "처음\n\n자세한 설명"]
    for a, b in zip(old, new, strict=True):
        assert exported.get_version("sub/a.md", b.version).content == wiki.get_version("sub/a.md", a.version).content
        assert f"commitid\t{a.version}".encode() in rcs_file(target / "sub").read_bytes()
    assert [e.message for e in exported.get_history("gone.md")][0] == "[deleted]"
    assert exported.external_changes().changes == []
    assert exported.reconcile().captured == []


@pytest.mark.parametrize(
    ("ours", "theirs", "settled", "history"),
    [
        # A side is the page's text there, or None where it has none.
        ("main", "side", "both", ["merge", "side", "main", "base"]),
        ("main", "side", "main", ["main", "side", "base"]),
        (None, "side", None, ["[deleted]", "side", "base"]),
        ("base", "side", None, ["[deleted]", "side", "base"]),
    ],
    ids=["new text", "our text", "our deletion", "deleted in the merge"],
)
def test_export_ends_the_way_a_merge_settled_it(
    root: Path, tmp_path: Path, ours: str | None, theirs: str, settled: str | None, history: list[str]
) -> None:
    git(root, "init", "--quiet", "--initial-branch=main")
    page = root / "a.md"

    def commit(text: str | None, message: str, day: int) -> None:
        if text is None:
            page.unlink(missing_ok=True)
        else:
            page.write_text(f"{text}\n")
        (root / "other.txt").write_text(message)
        git(root, "add", "--all")
        date = f"2026-01-0{day}T00:00:00"
        subprocess.run(  # noqa: S603
            ["git", "-c", "commit.gpgsign=false", "commit", "--quiet", f"--message={message}"],  # noqa: S607
            cwd=root,
            check=True,
            env={**os.environ, "GIT_AUTHOR_DATE": date, "GIT_COMMITTER_DATE": date}
            | {f"GIT_{role}_{part}": "x" for role in ("AUTHOR", "COMMITTER") for part in ("NAME", "EMAIL")},
        )

    commit("base", "base", 1)
    git(root, "switch", "--quiet", "--create", "side")
    commit(theirs, "side", 3)
    git(root, "switch", "--quiet", "main")
    commit(ours, "main", 2)
    with pytest.raises(subprocess.CalledProcessError):
        git(root, "merge", "side")
    commit(settled, "merge", 4)

    export(root, tmp_path / "out")
    exported = RcsFileStorage(tmp_path / "out")
    assert [e.message for e in exported.get_history("a.md")] == history
    assert exported.external_changes().changes == []
    assert exported.reconcile().captured == []


def test_export_takes_pages_that_only_a_merge_added_or_dropped(root: Path, tmp_path: Path) -> None:
    git(root, "init", "--quiet", "--initial-branch=main")
    wiki = GitFileStorage(root)
    wiki.write_page("Home.md", "x\n", author="a")
    git(root, "switch", "--quiet", "--create", "side")
    wiki.write_page("dropped.md", "one side only\n", author="a")
    git(root, "switch", "--quiet", "main")
    wiki.write_page("Home.md", "y\n", author="a")
    git(root, "merge", "--no-commit", "side")
    (root / "dropped.md").unlink()
    (root / "added.md").write_text("while merging\n")
    git(root, "add", "--all")
    git(root, "commit", "--quiet", "--message=merge")

    export(root, tmp_path / "out")
    exported = RcsFileStorage(tmp_path / "out")
    assert [e.message for e in exported.get_history("added.md")] == ["merge"]
    assert [e.message for e in exported.get_history("dropped.md")] == ["[deleted]", "Created dropped"]
    assert exported.external_changes().changes == []


def test_export_refuses_a_folder_in_use_and_a_clashing_name(root: Path, tmp_path: Path) -> None:
    git(root, "init", "--quiet")
    GitFileStorage(root).write_page("RCS/a.md", "x\n", author="a")
    with pytest.raises(ValueError, match="RCS/a.md"):
        export(root, tmp_path / "out")
    with pytest.raises(ValueError, match="not empty"):
        export(root, root)


def test_export_command_names_the_history_folder(root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    git(root, "init", "--quiet")
    GitFileStorage(root).write_page("RCS/a.md", "x\n", author="a")
    for name, status in ((".rcs", 0), ("..", 1), ("RCS", 1)):
        target = tmp_path / f"out{status}"
        monkeypatch.setattr("sys.argv", ["export_rcs", str(root), str(target), "--rcs-dir", name])
        assert main() == status
        assert target.exists() is (status == 0)
    assert (tmp_path / "out0/RCS/.rcs/a.md,v").is_file()


def test_simplercs_stays_the_default(root: Path) -> None:
    assert type(_local_storage(str(root), ".srcs", "auto", "RCS")) is LocalFileStorage
