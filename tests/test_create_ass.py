import subprocess
from pathlib import Path
from typing import Any

import pytest
from ass_parser import read_ass
from loader import load
from samples import ass, event, style

create_ass = load("create-ass")

CHAPTERS = b"""<?xml version="1.0"?>
<!DOCTYPE Chapters SYSTEM "matroskachapters.dtd">
<Chapters><EditionEntry>
<ChapterAtom><ChapterTimeStart>00:00:00.000000000</ChapterTimeStart>
<ChapterDisplay><ChapterString>Opening</ChapterString></ChapterDisplay></ChapterAtom>
<ChapterAtom><ChapterTimeStart>00:01:30.500000000</ChapterTimeStart>
<ChapterDisplay><ChapterString>Part A</ChapterString></ChapterDisplay></ChapterAtom>
</EditionEntry></Chapters>
"""


@pytest.mark.parametrize(
    ("text", "ms"),
    [
        ("00:01:30.500", 90_500),
        ("01:00:00.000000000", 3_600_000),
        ("1:02:03.004", 3_723_004),
        ("-00:00:01.000", -1000),
        ("00:00.250", 250),
    ],
)
def test_str_to_ms(text: str, ms: int) -> None:
    assert create_ass.str_to_ms(text) == ms


def test_str_to_ms_refuses() -> None:
    with pytest.raises(ValueError):
        create_ass.str_to_ms("1.5")


def test_creates_from_video_and_previous_episode(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def fake_run(
        command: list[Any], **_kwargs: Any
    ) -> subprocess.CompletedProcess:
        assert command[0] == "mkvextract"
        return subprocess.CompletedProcess(command, 0, stdout=CHAPTERS)

    monkeypatch.setattr(create_ass, "run", fake_run)
    video = tmp_path / "05.mkv"
    video.touch()
    previous = tmp_path / "en-04.ass"
    previous.write_text(
        ass(
            event("0:00:01.00", "0:00:05.00", "Song", style_name="Opening"),
            event("0:00:06.00", "0:00:07.00", "Dialogue from episode 4."),
            event("0:00:08.00", "0:00:09.00", "Show", actor="[series title]"),
            info={
                "Title": "Show - 04",
                "PlayResY": "480",
                "Video File": "source/04.mkv",
                "Audio File": "source/04.mkv",
            },
            styles=[style("Default"), style("Opening", font="Comic Sans")],
        )
    )
    monkeypatch.setattr("sys.argv", ["create-ass", str(video), str(previous)])

    create_ass.main()

    out = tmp_path / "en-05.ass"
    out.write_text(capsys.readouterr().out)
    result = read_ass(out)
    assert result.script_info["Video File"] == str(video)
    assert result.script_info["Audio File"] == str(video)
    assert "Title" not in result.script_info
    assert result.script_info["PlayResY"] == "480"
    assert [s.name for s in result.styles] == ["Default", "Opening"]
    assert [(e.actor, e.start, e.text) for e in result.events] == [
        ("[chapter]", 0, "Opening"),
        ("[chapter]", 90_500, "Part A"),
        ("", 1000, "Song"),
        ("[series title]", 8000, "Show"),
    ]
