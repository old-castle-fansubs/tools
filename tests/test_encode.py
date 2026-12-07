import subprocess
from pathlib import Path
from typing import Any

import pytest
from loader import load

encode = load("encode")


def test_crop_area() -> None:
    assert encode.CropArea.from_string("704:480:8:0") == encode.CropArea(
        704, 480, 8, 0
    )


def test_two_passes_to_the_target_size(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "source").mkdir()
    (tmp_path / "source" / "05-src.mkv").touch()
    (tmp_path / "ffmpeg2pass-0.log").touch()
    monkeypatch.chdir(tmp_path)
    commands: list[list[str]] = []

    def fake_run(
        command: list[Any], **_kwargs: Any
    ) -> subprocess.CompletedProcess:
        commands.append([str(part) for part in command])
        stdout = b"1440.0\n" if command[0] == "ffprobe" else b""
        return subprocess.CompletedProcess(command, 0, stdout=stdout)

    monkeypatch.setattr(encode.subprocess, "run", fake_run)
    monkeypatch.setattr(
        "sys.argv", ["encode", "05", "-t", "180M", "--crop", "704:480:8:0"]
    )

    encode.main()

    _probe, first, second = commands
    # 180 MiB over 24 minutes, less 128 kbit/s of audio
    expected = 180 * 1024 * 1024 / (1024 // 8) / 1440 - 128
    assert f"{expected:0f}k" in first
    assert first[first.index("-pass") + 1] == "1"
    assert "-an" in first
    assert second[second.index("-pass") + 1] == "2"
    assert "crop=704:480:8:0" in second
    assert second[-1] == "source/05.mkv"
    assert not (tmp_path / "ffmpeg2pass-0.log").exists()


def test_refuses_to_overwrite(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "source").mkdir()
    (tmp_path / "source" / "05-src.mkv").touch()
    (tmp_path / "source" / "05.mkv").touch()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("sys.argv", ["encode", "05", "-t", "180M"])
    with pytest.raises(RuntimeError, match="exists"):
        encode.main()
