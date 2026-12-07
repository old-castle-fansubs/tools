from pathlib import Path

import pytest
from ass_parser import read_ass
from loader import load
from samples import ass, event

copy_ass_for_tl = load("copy-ass-for-tl")


def episode(language: str, chapter: str, song: str, line: str) -> str:
    return ass(
        event(
            "0:00:00.00",
            "0:00:00.00",
            chapter,
            actor="[chapter]",
            kind="Comment",
        ),
        event("0:00:01.00", "0:00:05.00", song, actor="[karaoke]"),
        event("0:00:06.00", "0:00:08.00", line),
        info={"Title": f"Show ({language})", "Language": language},
    )


def test_starts_the_translation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "pl-01.ass").write_text(
        episode("pl_PL", "Czołówka", "Piosenka", "Cześć.")
    )
    (tmp_path / "en-01.ass").write_text(
        episode("en_US", "Opening", "Song", "Hi.")
    )
    (tmp_path / "pl-02.ass").write_text(
        episode("pl_PL", "Czołówka", "Piosenka", "Do widzenia.")
    )
    monkeypatch.setattr(
        "sys.argv",
        [
            "copy-ass-for-tl",
            str(tmp_path / "pl-02.ass"),
            "-b",
            str(tmp_path / "en-01.ass"),  # the base pair in either order
            str(tmp_path / "pl-01.ass"),
        ],
    )

    copy_ass_for_tl.main()

    result = read_ass(tmp_path / "en-02.ass")
    assert result.script_info["Language"] == "en_US"
    assert result.script_info["Title"] == "Show (en_US)"
    chapter, song, line = result.events
    assert chapter.text == "Opening"
    assert song.text == "Song"
    assert line.text == ""
    assert line.note == "Do widzenia."
    assert (line.start, line.end) == (6000, 8000)


def test_language_and_episode_from_path() -> None:
    assert copy_ass_for_tl.get_language_from_path(Path("en-12.ass")) == "en"
    assert copy_ass_for_tl.get_ep_number_from_path(Path("pl-07.ass")) == "07"


def test_read_ass_refuses(tmp_path: Path) -> None:
    with pytest.raises(RuntimeError, match="does not exist"):
        copy_ass_for_tl.read_ass(tmp_path / "en-01.ass")
    (tmp_path / "en-01.srt").touch()
    with pytest.raises(RuntimeError, match="not an ASS file"):
        copy_ass_for_tl.read_ass(tmp_path / "en-01.srt")
