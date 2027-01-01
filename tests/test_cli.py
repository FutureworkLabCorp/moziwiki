"""The `moziwiki` command (`moziwiki/__main__.py`)."""

import os
from importlib.metadata import entry_points
from typing import Any

import pytest
import uvicorn

from moziwiki import __version__
from moziwiki.__main__ import main


@pytest.fixture
def served(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """What `main()` hands to uvicorn, with `WIKI_ROOT` as it was at that moment."""
    seen: dict[str, Any] = {}

    def run(app: str, **kwargs: object) -> None:
        seen.update(kwargs, app=app, root=os.environ.get("WIKI_ROOT"))

    monkeypatch.setattr(uvicorn, "run", run)
    # Set first, so that monkeypatch puts back whatever `main()` writes over it.
    monkeypatch.setenv("WIKI_ROOT", "from-env")
    return seen


def test_the_folder_argument_wins_over_the_environment(served: dict[str, Any]) -> None:
    main(["./my-wiki", "--host", "0.0.0.0", "--port", "8790"])  # noqa: S104 -- nothing listens, `run` is a stub
    assert served == {
        "app": "moziwiki.main:app",
        "root": "./my-wiki",
        "host": "0.0.0.0",  # noqa: S104
        "port": 8790,
        "workers": 1,
    }


def test_without_arguments_it_keeps_the_environment_and_stays_on_this_machine(
    served: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("WEB_CONCURRENCY", "4")
    main([])
    assert (served["root"], served["host"], served["port"], served["workers"]) == ("from-env", "127.0.0.1", 8000, 1)


def test_an_empty_folder_name_is_left_for_the_settings_to_refuse(served: dict[str, Any]) -> None:
    main([""])
    assert served["root"] == ""


def test_the_installed_command_is_this_one(capsys: pytest.CaptureFixture[str]) -> None:
    (command,) = entry_points(group="console_scripts", name="moziwiki")
    with pytest.raises(SystemExit) as stopped:
        command.load()(["--version"])
    assert stopped.value.code == 0
    assert capsys.readouterr().out == f"moziwiki {__version__}\n"
