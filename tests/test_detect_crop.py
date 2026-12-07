import subprocess
from pathlib import Path
from typing import Any

import pytest
from loader import load

detect_crop = load("detect-crop")

FFMPEG = """\
[Parsed_cropdetect_0] x1:8 x2:711 crop=704:480:8:0
[Parsed_cropdetect_0] x1:8 x2:711 crop=704:480:8:0
[Parsed_cropdetect_0] x1:0 x2:719 crop=720:480:0:0
"""


def test_most_common() -> None:
    assert detect_crop.most_common([1, 2, 2, 3]) == 2


def test_prints_the_most_common_crop(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    (tmp_path / "source").mkdir()
    (tmp_path / "source" / "05-src.mkv").touch()
    monkeypatch.chdir(tmp_path)

    def fake_run(
        command: list[Any], **_kwargs: Any
    ) -> subprocess.CompletedProcess:
        assert command[0] == "ffmpeg" and "cropdetect" in command
        return subprocess.CompletedProcess(
            command, 0, stdout="", stderr=FFMPEG
        )

    monkeypatch.setattr(detect_crop.subprocess, "run", fake_run)
    monkeypatch.setattr("sys.argv", ["detect-crop", "05"])
    detect_crop.main()
    assert capsys.readouterr().out == "704:480:8:0\n"


def test_no_video(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "source").mkdir()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("sys.argv", ["detect-crop", "05"])
    with pytest.raises(RuntimeError, match="No video"):
        detect_crop.main()
