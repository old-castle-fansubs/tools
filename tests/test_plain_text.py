from pathlib import Path

import pytest
from loader import load
from samples import ass, event

plain_text = load("plain-text")


def test_prints_the_dialogue(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    path = tmp_path / "en-01.ass"
    path.write_text(
        ass(
            event("0:00:00.00", "0:00:00.00", "Opening", actor="[chapter]"),
            event("0:00:01.00", "0:00:02.00", r"{\i1}Hello{\i0},\Nworld."),
            event("0:00:03.00", "0:00:04.00", "Bye.", actor="Enrico"),
        )
    )
    monkeypatch.setattr("sys.argv", ["plain-text", str(path)])
    plain_text.main()
    assert capsys.readouterr().out == "Hello, world.\nBye.\n"


def test_missing_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("sys.argv", ["plain-text", str(tmp_path / "nope.ass")])
    with pytest.raises(RuntimeError, match="does not exist"):
        plain_text.main()
