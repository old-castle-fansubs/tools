import json
import subprocess
from pathlib import Path
from typing import Any

import pytest
from loader import load

extract_ass = load("extract-ass")

INFO = {
    "tracks": [
        {"id": 0, "type": "video"},
        {"id": 2, "type": "subtitles"},
        {"id": 3, "type": "subtitles"},
    ],
    "attachments": [
        {"id": 1, "file_name": "arial.ttf"},
        {"id": 2, "file_name": "comic.ttf"},
    ],
}


@pytest.fixture(name="commands")
def fixture_commands(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    commands: list[list[str]] = []

    def fake_run(
        command: list[Any], **_kwargs: Any
    ) -> subprocess.CompletedProcess:
        command = [str(part) for part in command]
        commands.append(command)
        if command[:2] == ["mkvmerge", "-J"]:
            stdout = json.dumps(INFO).encode()
        elif command[0] == "mkvextract":
            stdout = f"data of {command[-1]}".encode()
        else:
            stdout = b""
        return subprocess.CompletedProcess(command, 0, stdout=stdout)

    monkeypatch.setattr(extract_ass, "run", fake_run)
    return commands


def test_subs(tmp_path: Path, commands: list[list[str]]) -> None:
    out = tmp_path / "out" / "en.ass"
    extract_ass.extract_subtitles(tmp_path / "a.mkv", out, track_num=1)
    assert out.read_text() == "data of 3:/dev/stdout"


def test_subs_to_stdout(
    tmp_path: Path,
    commands: list[list[str]],
    capsys: pytest.CaptureFixture[str],
) -> None:
    extract_ass.extract_subtitles(tmp_path / "a.mkv", Path("-"), track_num=0)
    assert capsys.readouterr().out == "data of 2:/dev/stdout"


def test_no_subs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, commands: list[list[str]]
) -> None:
    monkeypatch.setitem(INFO, "tracks", [{"id": 0, "type": "video"}])
    with pytest.raises(extract_ass.ExtractionError, match="no subtitles"):
        extract_ass.extract_subtitles(tmp_path / "a.mkv", Path("-"), 0)


def test_attachments(tmp_path: Path, commands: list[list[str]]) -> None:
    extract_ass.extract_attachments(tmp_path / "a.mkv", tmp_path / "fonts")
    assert sorted(p.name for p in (tmp_path / "fonts").iterdir()) == [
        "arial.ttf",
        "comic.ttf",
    ]
    assert (
        tmp_path / "fonts" / "comic.ttf"
    ).read_text() == "data of 2:/dev/stdout"


def test_attachments_with_one_name_are_numbered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, commands: list[list[str]]
) -> None:
    monkeypatch.setitem(
        INFO,
        "attachments",
        [
            {"id": 1, "file_name": "font.ttf"},
            {"id": 2, "file_name": "comic.ttf"},
            {"id": 3, "file_name": "font.ttf"},
        ],
    )
    extract_ass.extract_attachments(tmp_path / "a.mkv", tmp_path / "fonts")
    assert sorted(p.name for p in (tmp_path / "fonts").iterdir()) == [
        "1_font.ttf",
        "3_font.ttf",
        "comic.ttf",
    ]


def test_attachment_names_stay_in_the_output_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, commands: list[list[str]]
) -> None:
    monkeypatch.setitem(
        INFO, "attachments", [{"id": 1, "file_name": "../../evil.ttf"}]
    )
    extract_ass.extract_attachments(tmp_path / "a.mkv", tmp_path / "fonts")
    assert [p.name for p in (tmp_path / "fonts").iterdir()] == ["evil.ttf"]
    assert not (tmp_path / "evil.ttf").exists()


def test_needs_a_subcommand(
    monkeypatch: pytest.MonkeyPatch, commands: list[list[str]]
) -> None:
    monkeypatch.setattr("sys.argv", ["extract-ass"])
    with pytest.raises(SystemExit):
        extract_ass.main()
