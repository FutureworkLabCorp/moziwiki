"""`scripts/export_srcs.py`. What it shares with `export_rcs.py` is tested in `test_rcs_storage.py`."""

from pathlib import Path

import pytest
from tests.test_git_storage import git

from export_srcs import export, main
from moziwiki.dependencies import _local_storage
from moziwiki.storage.git import GitFileStorage
from moziwiki.storage.local import LocalFileStorage


@pytest.fixture
def root(tmp_path: Path) -> Path:
    path = tmp_path / "wiki"
    path.mkdir()
    git(path, "init", "--quiet", "--initial-branch=main")
    return path


def test_export_carries_a_git_wiki_over(root: Path, tmp_path: Path) -> None:
    wiki = GitFileStorage(root)
    wiki.write_page("old name.md", "하나\n둘\n셋\n넷\n", author="홍길동", message="처음\n\n자세한 설명")
    wiki.move_page("old name.md", "sub/a.md", author="bob")
    wiki.write_page("sub/a.md", "하나\n둘\nwhoever @admin\n다섯", author="bob", message="edit")
    wiki.write_page("gone.md", "x\n", author="bob")
    (root / "gone.md").unlink()
    (root / "dos.md").write_bytes(b"one\r\ntwo\r\n")
    (root / "logo.png").write_bytes(b"\x89PNG\r\n\x00\xff")
    git(root, "add", "--all")
    git(root, "commit", "--quiet", "--message=drop a page")

    target = tmp_path / "out"
    assert export(root, target) == (4, 8)  # "old name.md" stays, as a deleted page
    assert (target / "logo.png").read_bytes() == b"\x89PNG\r\n\x00\xff"
    assert (target / "dos.md").read_bytes() == b"one\r\ntwo\r\n"

    exported = _local_storage(str(target), ".srcs", "auto", "RCS")
    assert type(exported) is LocalFileStorage
    assert exported.list_page_paths() == wiki.list_page_paths()
    old, new = wiki.get_history("sub/a.md"), exported.get_history("sub/a.md")
    assert [(e.author, e.date) for e in new] == [(e.author, e.date) for e in old]
    assert [e.message for e in new] == ["edit", "[moved to sub/a.md]", "처음\n\n자세한 설명"]
    for a, b in zip(old, new, strict=True):
        text = wiki.get_version("sub/a.md", a.version).content
        assert exported.get_version("sub/a.md", b.version).content.rstrip("\n") == text.rstrip("\n")
    assert [e.message for e in exported.get_history("gone.md")][0] == "[deleted]"
    assert exported.external_changes().changes == []
    assert exported.reconcile().captured == []


def test_export_stops_where_simplercs_would_lose_an_old_version(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    wiki = GitFileStorage(root)
    # SimpleRCS 0.2.6 gives back "a\nB" for the first one (wkpark/SimpleRCS#30).
    first = wiki.write_page("a.md", "a\x0cb\nc\n", author="a")
    wiki.write_page("a.md", "a\x0cB\nc\n", author="a", if_match=first.version)
    monkeypatch.setattr("sys.argv", ["export_srcs.py", str(root), str(tmp_path / "out")])
    assert main() == 1
    assert "a.md: SimpleRCS cannot store this history" in capsys.readouterr().err


def test_export_stops_at_an_old_version_that_is_not_utf8(root: Path, tmp_path: Path) -> None:
    for text in ("한글 문서\n".encode("euc-kr"), "한글 문서\n".encode()):
        (root / "a.md").write_bytes(text)
        git(root, "add", "--all")
        git(root, "commit", "--quiet", "--message=save")
    with pytest.raises(ValueError, match=r"a\.md: SimpleRCS cannot store this history"):
        export(root, tmp_path / "out")


def test_export_refuses_a_wiki_that_already_has_simplercs_history(root: Path, tmp_path: Path) -> None:
    LocalFileStorage(root).write_page("a.md", "x\n", author="a")
    git(root, "add", "--all")
    git(root, "commit", "--quiet", "--message=both")
    with pytest.raises(ValueError, match=r"a folder named \.srcs"):
        export(root, tmp_path / "out")
