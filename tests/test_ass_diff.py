from pathlib import Path

import pytest
from loader import load
from samples import ass, event

ass_diff = load("ass-diff")

OLD = ass(
    event("0:00:01.00", "0:00:02.00", "Hello."),
    event("0:00:03.00", "0:00:04.00", "Wrong line."),
    event("0:00:05.00", "0:00:06.00", "Retimed."),
    event("0:00:07.00", "0:00:08.00", "Gone."),
)
NEW = ass(
    event("0:00:01.00", "0:00:02.00", "Hello."),
    event("0:00:03.00", "0:00:04.00", "Right line."),
    event("0:00:05.50", "0:00:06.00", "Retimed."),
    event("0:00:09.00", "0:00:10.00", r"Brand\Nnew."),
)


def run(monkeypatch: pytest.MonkeyPatch, *argv: str) -> int:
    monkeypatch.setattr("sys.argv", ["ass-diff", *argv])
    with pytest.raises(SystemExit) as exit_info:
        ass_diff.main()
    return int(exit_info.value.code or 0)


def test_collect_changes() -> None:
    changes = ass_diff.collect_changes(
        ass_diff.load(OLD, False), ass_diff.load(NEW, False)
    )
    assert [type(change).__name__ for change in changes] == [
        "LineChangedText",
        "LineChangedTime",
        "LineRemoved",
        "LineAdded",
    ]
    assert "Line #2\n    Wrong line. →\n    Right line." in str(changes[0])
    assert str(changes[1]) == "Line #3\n    Fixed timing\n"
    assert "Line #4" in str(changes[2]) and "Removed" in str(changes[2])
    assert str(changes[3]).startswith("After #4\n    Missing line →")
    assert "Brand new." in str(changes[3])


def test_keep_newlines() -> None:
    (added,) = [
        change
        for change in ass_diff.collect_changes(
            ass_diff.load(OLD, True), ass_diff.load(NEW, True)
        )
        if isinstance(change, ass_diff.LineAdded)
    ]
    assert r"Brand\Nnew." in str(added)


def test_files(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    (tmp_path / "old.ass").write_text(OLD)
    (tmp_path / "new.ass").write_text(NEW)
    (tmp_path / "same.ass").write_text(OLD)

    assert (
        run(
            monkeypatch,
            "files",
            str(tmp_path / "old.ass"),
            str(tmp_path / "new.ass"),
        )
        == 1
    )
    assert "Fixed timing" in capsys.readouterr().out
    assert (
        run(
            monkeypatch,
            "files",
            str(tmp_path / "old.ass"),
            str(tmp_path / "same.ass"),
        )
        == 0
    )
    assert capsys.readouterr().out == ""


def test_dir(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    old, new = tmp_path / "old", tmp_path / "new"
    old.mkdir()
    new.mkdir()
    (old / "01.ass").write_text(OLD)
    (new / "01.ass").write_text(NEW)
    (old / "02.ass").write_text(OLD)
    (old / "notes.txt").write_text("not subtitles")

    assert run(monkeypatch, "dir", "-q", str(old), str(new)) == 0
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "01.ass differs" in captured.err
    assert "02.ass does not exist" in captured.err


def test_git(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import git

    repo = git.Repo.init(tmp_path)
    with repo.config_writer() as config:
        config.set_value("user", "name", "Test")
        config.set_value("user", "email", "test@example.com")
    path = tmp_path / "en-05.ass"
    path.write_text(OLD)
    repo.index.add([str(path)])
    repo.index.commit("first")
    path.write_text(NEW)
    repo.index.add([str(path)])
    repo.index.commit("second")
    monkeypatch.chdir(tmp_path)

    assert run(monkeypatch, "git") == 0
    out = capsys.readouterr().out
    assert out.startswith("Episode 05\n----------\n")
    assert "Right line." in out
