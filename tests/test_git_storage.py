"""`GitFileStorage` and the `WIKI_ENGINE` choice that selects it."""

import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from moziwiki.config import Settings, get_settings
from moziwiki.dependencies import _local_storage, get_storage
from moziwiki.main import app
from moziwiki.storage.exceptions import (
    DestinationExistsError,
    LiveFileChangedError,
    PageConflictError,
    PageNotFoundError,
    PreconditionRequiredError,
    StorageAccessError,
    StorageMisconfiguredError,
    VersionNotFoundError,
)
from moziwiki.storage.git import GitFileStorage
from moziwiki.storage.local import LocalFileStorage


def git(root: Path, *args: str) -> str:
    identity = ["-c", "user.name=Someone", "-c", "user.email=s@example.com", "-c", "commit.gpgsign=false"]
    return subprocess.run(  # noqa: S603
        ["git", *identity, "-c", "core.quotepath=off", *args],  # noqa: S607
        cwd=root,
        check=True,
        capture_output=True,
        text=True,
    ).stdout


@pytest.fixture
def root(tmp_path: Path) -> Path:
    path = tmp_path / "wiki"
    path.mkdir()
    git(path, "init", "--quiet")
    return path


@pytest.fixture
def storage(root: Path) -> GitFileStorage:
    return GitFileStorage(root)


def log(root: Path) -> list[str]:
    return git(root, "log", "--format=%an|%s").splitlines()


def test_a_write_is_one_commit_by_its_author(storage: GitFileStorage, root: Path) -> None:
    created = storage.write_page("결정-로그.md", "하나\n", author="홍길동 <hong@example.com>", message="처음")
    updated = storage.write_page("결정-로그.md", "둘\n", author="alice", if_match=created.version)

    assert created.created
    assert not updated.created
    assert log(root) == ["alice|Updated 결정-로그", "홍길동|처음"]
    assert git(root, "log", "-1", "--skip=1", "--format=%an %ae|%cn %ce").strip() == (
        "홍길동 hong@example.com|홍길동 hong@example.com"
    )
    assert git(root, "status", "--porcelain") == ""
    assert storage.read_page("결정-로그.md") == updated
    assert git(root, "rev-parse", "HEAD").startswith(updated.version)


def test_an_unchanged_write_adds_no_commit(storage: GitFileStorage, root: Path) -> None:
    first = storage.write_page("a.md", "x\n", author="alice")
    again = storage.write_page("a.md", "x\n", author="bob")
    assert again.version == first.version
    assert len(log(root)) == 1


def test_preconditions(storage: GitFileStorage) -> None:
    first = storage.write_page("a.md", "1\n", author="a")
    storage.write_page("a.md", "2\n", author="a")
    with pytest.raises(PageConflictError):
        storage.write_page("a.md", "3\n", author="a", if_match=first.version)
    with pytest.raises(PageConflictError):
        storage.write_page("a.md", "3\n", author="a", if_none_match="*")
    with pytest.raises(PreconditionRequiredError):
        storage.write_page("a.md", "3\n", author="a", require_precondition=True)
    with pytest.raises(PageConflictError):
        storage.delete_page("a.md", author="a", if_match=first.version)
    assert storage.read_page("a.md").content == "2\n"


def test_a_commit_that_arrives_from_elsewhere_invalidates_if_match(storage: GitFileStorage, root: Path) -> None:
    mine = storage.write_page("a.md", "1\n", author="a")
    (root / "a.md").write_text("pulled\n")
    git(root, "commit", "--quiet", "-am", "from a pull")

    assert storage.get_history("a.md")[0].message == "from a pull"
    with pytest.raises(PageConflictError):
        storage.write_page("a.md", "2\n", author="a", if_match=mine.version)


def test_an_edit_made_outside_the_wiki_becomes_its_own_commit(storage: GitFileStorage, root: Path) -> None:
    storage.write_page("a.md", "1\n", author="a")
    (root / "a.md").write_text("in an editor\n")
    storage.write_page("a.md", "2\n", author="b")

    assert log(root) == ["b|Updated a", "(external edit)|[external edit]", "a|Created a"]
    captured = storage.get_history("a.md")[1].version
    assert storage.get_version("a.md", captured).content == "in an editor\n"


def test_a_file_saved_during_the_write_is_not_overwritten(
    storage: GitFileStorage, root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    storage.write_page("a.md", "1\n", author="a")
    capture = storage._capture

    def capture_then_race(rel_path: str, page_path: Path):
        result = capture(rel_path, page_path)
        page_path.write_text(page_path.read_text() + "saved meanwhile\n")
        return result

    monkeypatch.setattr(storage, "_capture", capture_then_race)
    with pytest.raises(LiveFileChangedError):
        storage.write_page("a.md", "2\n", author="a")
    with pytest.raises(LiveFileChangedError):
        storage.delete_page("a.md", author="a")
    with pytest.raises(LiveFileChangedError):
        storage.move_page("a.md", "b.md", author="a")
    assert (root / "a.md").read_text() == "1\n" + "saved meanwhile\n" * 3


def test_reconcile_commits_every_outside_edit_once(storage: GitFileStorage, root: Path) -> None:
    storage.write_page("a.md", "1\n", author="a")
    (root / "a.md").write_text("2\n")
    (root / "new.md").write_text("n\n")

    report = storage.reconcile()
    assert (report.scanned, [p.path for p in report.captured], report.failed) == (2, ["a.md", "new.md"], [])
    assert storage.reconcile().captured == []


def test_only_the_page_is_committed(storage: GitFileStorage, root: Path) -> None:
    storage.write_page("a.md", "1\n", author="a")
    (root / "b.md").write_text("staged by a person\n")
    git(root, "add", "b.md")
    storage.write_page("a.md", "2\n", author="a")
    assert git(root, "show", "--name-only", "--format=", "HEAD").split() == ["a.md"]
    assert git(root, "diff", "--cached", "--name-only").split() == ["b.md"]


def test_history_follows_a_move(storage: GitFileStorage, root: Path) -> None:
    first = storage.write_page("Old.md", "one\ntwo\nthree\n", author="a")
    storage.write_page("Hub.md", "[x](Old)\n", author="a")

    result = storage.move_page("Old.md", "docs/New.md", author="b", rewrite_links=True)

    assert result.rewritten == ["Hub.md"]
    assert storage.read_page("Hub.md").content == "[x](New)\n"
    assert [e.message for e in storage.get_history("docs/New.md")] == ["[moved to docs/New.md]", "Created Old"]
    assert storage.get_version("docs/New.md", first.version).content == "one\ntwo\nthree\n"
    assert storage.get_history("Old.md")[0].message == "[moved to docs/New.md]"
    with pytest.raises(PageNotFoundError):
        storage.read_page("Old.md")
    with pytest.raises(DestinationExistsError):
        storage.move_page("Hub.md", "docs/New.md", author="b")


def test_a_deleted_page_keeps_its_history_and_can_come_back(storage: GitFileStorage, root: Path) -> None:
    first = storage.write_page("dir/a.md", "1\n", author="a")
    storage.delete_page("dir/a.md", author="b")

    assert not (root / "dir").exists()
    assert git(root, "ls-files") == ""
    history = storage.get_history("dir/a.md")
    assert [e.message for e in history] == ["[deleted]", "Created a"]
    assert storage.get_version("dir/a.md", history[0].version).content == ""
    assert storage.get_version("dir/a.md", first.version).content == "1\n"
    with pytest.raises(PageNotFoundError):
        storage.delete_page("dir/a.md", author="b")
    assert storage.write_page("dir/a.md", "back\n", author="a", if_none_match="*").created


def test_a_page_deleted_outside_is_reported_and_can_be_recorded(storage: GitFileStorage, root: Path) -> None:
    storage.write_page("a.md", "text\n", author="a")
    storage.write_page("b.md", "other", author="a")
    (root / "a.md").unlink()
    (root / "b.md").rename(root / "c.md")

    changes = {c.path: (c.verdict, c.moved_to) for c in storage.external_changes().changes}
    assert changes == {"a.md": ("deleted", None), "b.md": ("renamed", "c.md")}

    storage.delete_page("a.md", author="a")
    assert [c.path for c in storage.external_changes().changes] == ["b.md"]


def test_versions_and_diffs(storage: GitFileStorage) -> None:
    a = storage.write_page("a.md", "x\ny\n", author="a").version
    b = storage.write_page("a.md", "x\nz\n", author="a").version
    other = storage.write_page("other.md", "secret\n", author="a").version

    assert storage.diff_versions("a.md", a, b).diff == (
        f"--- Version {a}\n+++ Version {b}\n@@ -1,2 +1,2 @@\n x\n-y\n+z\n"
    )
    for unknown in (other, "0" * 12, a[:3]):
        with pytest.raises(VersionNotFoundError):
            storage.get_version("a.md", unknown)


def test_listing_agrees_with_reading(storage: GitFileStorage, root: Path) -> None:
    storage.write_page("a.md", "1\n", author="a")
    storage.write_page("dir/b.md", "1\n", author="b")
    storage.move_page("a.md", "c.md", author="c")
    (root / "untracked.md").write_text("u\n")

    for page in storage.list_pages():
        assert page.version == storage.read_page(page.path).version, page.path
    assert {p.path: p.author for p in storage.list_pages()} == {"c.md": "c", "dir/b.md": "b", "untracked.md": ""}


@pytest.mark.parametrize("name", ["a [b] *.md", ":(top)x.md", 'q"uote.md', "-n.md", "백\\슬래시.md"])
def test_a_page_name_is_never_a_git_pattern_or_option(storage: GitFileStorage, root: Path, name: str) -> None:
    storage.write_page("a b 1.md", "bystander\n", author="a")
    (root / "a b 1.md").write_text("edited outside\n")
    page = storage.write_page(name, "x\n", author="--amend", message="# not a comment")
    assert log(root)[0] == "--amend|# not a comment"
    assert storage.get_version(name, page.version).content == "x\n"
    storage.delete_page(name, author="...")
    assert log(root)[0] == "anonymous|[deleted]"
    assert git(root, "status", "--porcelain").strip().startswith("M")


def test_a_refused_commit_leaves_the_files_as_they_were(storage: GitFileStorage, root: Path) -> None:
    storage.write_page("a.md", "1\n", author="a")
    hook = root / ".git" / "hooks" / "pre-commit"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text("#!/bin/sh\nexit 1\n")
    hook.chmod(0o755)

    for refused in (
        lambda: storage.write_page("a.md", "2\n", author="a"),
        lambda: storage.write_page("new.md", "2\n", author="a"),
        lambda: storage.delete_page("a.md", author="a"),
        lambda: storage.move_page("a.md", "b.md", author="a"),
        lambda: storage.store_asset("x.png", b"x"),
    ):
        with pytest.raises(StorageAccessError):
            refused()
    assert [p.name for p in root.glob("*.md")] == ["a.md"]
    assert (root / "a.md").read_text() == "1\n"
    assert git(root, "status", "--porcelain") == ""


def test_a_merge_in_progress_is_left_alone(storage: GitFileStorage, root: Path) -> None:
    storage.write_page("a.md", "base\n", author="a")
    git(root, "branch", "other")
    storage.write_page("a.md", "ours\n", author="a")
    git(root, "switch", "--quiet", "other")
    storage.write_page("a.md", "theirs\n", author="a")
    with pytest.raises(subprocess.CalledProcessError):
        git(root, "merge", "-")

    before = git(root, "status", "--porcelain"), (root / "a.md").read_text()
    assert before[0] == "UU a.md\n"
    for page in ("a.md", "b.md"):
        with pytest.raises(StorageAccessError):
            storage.write_page(page, "from the wiki\n", author="a")
    assert (git(root, "status", "--porcelain"), (root / "a.md").read_text()) == before


def test_an_upload_is_committed(storage: GitFileStorage, root: Path) -> None:
    assert storage.store_asset("그림.png", b"x") == "attachments/그림.png"
    assert log(root) == ["anonymous|Uploaded 그림.png"]


def test_an_inherited_git_dir_is_ignored(
    storage: GitFileStorage, root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GIT_DIR", str(tmp_path / "elsewhere"))
    storage.write_page("a.md", "1\n", author="a")
    monkeypatch.delenv("GIT_DIR")
    assert len(log(root)) == 1


def test_auto_picks_git_only_for_a_repository_without_a_simplercs_history(root: Path, tmp_path: Path) -> None:
    assert isinstance(_local_storage(str(root), ".srcs", "auto", "RCS"), GitFileStorage)
    assert not isinstance(_local_storage(str(root), ".srcs", "srcs", "RCS"), GitFileStorage)

    LocalFileStorage(root).write_page("a.md", "x\n", author="a")
    _local_storage.cache_clear()
    assert not isinstance(_local_storage(str(root), ".srcs", "auto", "RCS"), GitFileStorage)
    assert not isinstance(_local_storage(str(tmp_path / "plain"), ".srcs", "auto", "RCS"), GitFileStorage)
    _local_storage.cache_clear()


def test_startup_refuses_anything_but_the_top_of_a_repository(root: Path, tmp_path: Path) -> None:
    GitFileStorage(root).check_usable()
    (root / "sub").mkdir()
    (tmp_path / "plain").mkdir()
    for wrong in (root / "sub", tmp_path / "plain"):
        with pytest.raises(StorageMisconfiguredError):
            GitFileStorage(wrong).check_usable()


def test_an_edit_without_a_name_is_the_default_authors(storage: GitFileStorage, root: Path) -> None:
    settings = Settings(root=root, default_author="홍길동 <hong@example.com>")
    app.dependency_overrides |= {get_storage: lambda: storage, get_settings: lambda: settings}
    try:
        client = TestClient(app)
        client.put("/pages/a.md", json={"content": "x\n"})
        client.post("/assets", files={"file": ("a.png", b"x", "image/png")})
        client.post("/assets", files={"file": ("b.png", b"x", "image/png")}, headers={"X-Wiki-Author": "alice"})
        editor = client.get("/wiki/a/edit").text
    finally:
        app.dependency_overrides.clear()

    assert git(root, "log", "--format=%an|%ae|%s").splitlines() == [
        "alice||Uploaded b.png",
        "홍길동|hong@example.com|Uploaded a.png",
        "홍길동|hong@example.com|Created a",
    ]
    assert "blank: 홍길동)" in editor
    assert "hong@example.com" not in editor


def test_the_screens_accept_commit_hashes(storage: GitFileStorage) -> None:
    app.dependency_overrides[get_storage] = lambda: storage
    try:
        client = TestClient(app)
        a = client.put("/pages/a.md", json={"content": "하나\n"}).json()["version"]
        response = client.put("/pages/a.md", json={"content": "둘\n"}, headers={"If-Match": f'"{a}"'})
        b = response.json()["version"]
        assert response.headers["etag"] == f'"{b}"'
        assert client.get(f"/pages/a.md/versions/{a}").json()["content"] == "하나\n"
        assert "하나" in client.get(f"/wiki/a.md/versions/{a}").text
        assert "+둘" in client.get(f"/wiki/a.md/history?a={a}&b={b}").text
        assert "하나" in client.get(f"/wiki/a.md/edit?version={a}").text
        assert client.get("/recent-changes").json()[0]["version"] == b
    finally:
        app.dependency_overrides.clear()


def test_screens_show_a_short_hash_and_link_to_the_full_version(storage: GitFileStorage) -> None:
    version = storage.write_page("a.md", "x\n", author="a").version
    storage.write_page("a.md", "y\n", author="a")
    app.dependency_overrides[get_storage] = lambda: storage
    try:
        client = TestClient(app)
        history = client.get("/wiki/a/history").text
        assert f'class="version-badge">{version[:7]}<' in history
        assert f"/wiki/a?action=recall&amp;rev={version}" in history
        assert f"@ {version[:7]}</h1>" in client.get(f"/wiki/a?action=raw&rev={version}").text
        editor = client.get(f"/wiki/a/edit?version={version}").text
        assert f">{version[:7]}</a>" in editor and f'value="Revert to {version[:7]}"' in editor
        # The short form is what a reader copies into an address.
        assert "+y" in client.get(f"/wiki/a/history?a={version[:7]}&b={storage.read_page('a.md').version[:7]}").text
    finally:
        app.dependency_overrides.clear()


def test_simplercs_versions_keep_their_prefix(client: TestClient) -> None:
    client.put("/pages/a.md", json={"content": "x\n"})
    assert 'class="version-badge head">v1.0<' in client.get("/wiki/a").text
