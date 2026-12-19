import io
from pathlib import Path

import pytest
from loader import load

preview = load("preview")


def test_subs_in_language_order() -> None:
    paths = [Path("01-ja.ass"), Path("01-pl.ass"), Path("01-en.ass")]
    assert preview.sort_subs(paths) == [
        Path("01-en.ass"),
        Path("01-pl.ass"),
        Path("01-ja.ass"),
    ]


def test_finds_the_episode_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in ["01.bsub", "01-en.ass", "x-01.srt", "010.bsub", "01.txt"]:
        (tmp_path / name).touch()
    (tmp_path / "source").mkdir()
    (tmp_path / "source" / "01.mkv").touch()
    monkeypatch.chdir(tmp_path)
    assert sorted(p.name for p in preview.get_subs_paths("01")) == [
        "01-en.ass",
        "01.bsub",
        "x-01.srt",
    ]
    assert preview.get_video_path("01") == Path("source/01.mkv")


def test_bsub_languages(tmp_path: Path) -> None:
    path = tmp_path / "01.bsub"
    path.write_text("[Script Info]\nLanguages: ja, pl, en, xx\n\n[Events]\n")
    assert preview.bsub_languages(path) == ["ja", "pl", "en"]


def test_mpv_gets_the_subs_and_fonts() -> None:
    command = preview.mpv_command(
        Path("v.mkv"),
        [Path("a.ass")],
        Path("f"),
        Path("c.txt"),
        Path("r.lua"),
        ["--start=51"],
    )
    assert command == [
        "mpv",
        "v.mkv",
        "--sub-files-append=a.ass",
        "--sid=1",
        "--sub-fonts-dir=f",
        "--embeddedfonts=no",
        "--chapters-file=c.txt",
        "--script=r.lua",
        "--start=51",
    ]


ASS = """\
[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
Comment: 0,0:12:04.76,0:12:04.76,Default,[chapter],0,0,0,,Eyecatch
Comment: 0,0:00:00.08,0:00:00.08,Default,[chapter],0,0,0,,{\\i1}Opening
Comment: 0,0:00:49.96,0:00:49.96,Default,[chapter],0,0,0,,#Skipped
Comment: 0,0:00:50.00,0:00:50.00,Default,[chapter],0,0,0,,$Hidden
Dialogue: 0,0:00:51.00,0:00:52.00,Default,Mako,0,0,0,,Part A, really
Dialogue: 0,0:01:00.00,0:01:00.00,Default,[chapter],0,0,0,,A=B; C
"""


def test_chapters_from_ass(tmp_path: Path) -> None:
    path = tmp_path / "01-en.ass"
    path.write_text(ASS)
    chapters = preview.get_chapters(path)
    assert chapters == [
        (80, "Opening"),
        (60000, "A=B; C"),
        (724760, "Eyecatch"),
    ]
    out = tmp_path / "chapters.txt"
    preview.chapters_file(chapters, out)
    assert out.read_text().splitlines() == [
        ";FFMETADATA1",
        "[CHAPTER]",
        "TIMEBASE=1/1000",
        "START=80",
        "END=60000",
        "title=Opening",
        "[CHAPTER]",
        "TIMEBASE=1/1000",
        "START=60000",
        "END=724760",
        "title=A\\=B\\; C",
        "[CHAPTER]",
        "TIMEBASE=1/1000",
        "START=724760",
        "END=724761",
        "title=Eyecatch",
    ]


def test_no_chapters_from_srt(tmp_path: Path) -> None:
    path = tmp_path / "01-en.srt"
    path.write_text("1\n00:00:01,000 --> 00:00:02,000\nHi\n")
    assert preview.get_chapters(path) == []


def test_lua_string_escapes() -> None:
    assert preview.lua_string('a "b"\\c\nd') == '"a \\"b\\"\\\\c\\nd"'


def test_reload_script_lists_the_exports(tmp_path: Path) -> None:
    path = tmp_path / "r.lua"
    preview.reload_script([["env", "X=1", "uv"], ["uv", "a b"]], path)
    text = path.read_text()
    assert 'local exports = {{"env", "X=1", "uv"}, {"uv", "a b"}}' in text
    assert 'mp.add_forced_key_binding("ctrl+r"' in text


def test_export_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "01.bsub"
    path.write_text("[Script Info]\nLanguages: ja, en\n")
    monkeypatch.setenv("OC_BUBBLESUB2", "/b2")
    command = preview.export_command(path, tmp_path / "out")
    assert command[:3] == ["env", "PYTHONPATH=/b2", "uv"]
    assert command[-5:] == [
        str(path),
        "ja",
        "en",
        "-o",
        str((tmp_path / "out").resolve()),
    ]


class FakeExport:
    """Stands in for bubblesub2.export --progress."""

    def __init__(self, command: list[str], **_kwargs: object) -> None:
        self.command = command
        self.stderr = io.StringIO(
            "progress 0 2\nprogress 1 2\na warning\nprogress 2 2\n"
        )
        self.stdout = io.StringIO("out/01-ja.ass\nout/01-en.ass\n")
        self.returncode = 0

    def wait(self) -> int:
        return self.returncode


def test_export_bsub_shows_progress_and_returns_the_files(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    path = tmp_path / "01.bsub"
    path.write_text("[Script Info]\nLanguages: ja, en\n")
    monkeypatch.setenv("OC_BUBBLESUB2", "/b2")
    started: list[FakeExport] = []

    def popen(command: list[str], **kwargs: object) -> FakeExport:
        started.append(FakeExport(command, **kwargs))
        return started[-1]

    monkeypatch.setattr(preview.subprocess, "Popen", popen)
    written = preview.export_bsub(path, tmp_path / "out")
    assert written == [Path("out/01-ja.ass"), Path("out/01-en.ass")]
    assert started[0].command[-1] == "--progress"
    err = capsys.readouterr().err
    assert "a warning" in err
    assert "progress 1 2" not in err


def test_a_failed_export_stops_the_preview(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "01.bsub"
    path.write_text("[Script Info]\nLanguages: en\n")
    monkeypatch.setenv("OC_BUBBLESUB2", "/b2")

    def popen(command: list[str], **kwargs: object) -> FakeExport:
        failed = FakeExport(command, **kwargs)
        failed.returncode = 1
        return failed

    monkeypatch.setattr(preview.subprocess, "Popen", popen)
    with pytest.raises(SystemExit, match="couldn't export"):
        preview.export_bsub(path, tmp_path / "out")


def test_mpv_crops_the_picture_when_asked() -> None:
    command = preview.mpv_command(
        Path("v.mkv"), [], Path("f"), None, None, [], "1440x1080+240+0"
    )
    assert command[:3] == ["mpv", "v.mkv", "--video-crop=1440x1080+240+0"]


def test_video_crop_from_the_bsub_or_its_includes(tmp_path: Path) -> None:
    (tmp_path / "common.bsub").write_text(
        "[Script Info]\nVideo Crop: 1440:1080:240:0\n\n[Events]\n",
        encoding="utf-8",
    )
    (tmp_path / "05.bsub").write_text(
        "[Script Info]\nInclude: common.bsub\nLanguages: pl, en\n\n[Events]\n",
        encoding="utf-8",
    )
    (tmp_path / "06.bsub").write_text(
        "[Script Info]\nVideo Crop: 640:480:0:0\nInclude: common.bsub\n",
        encoding="utf-8",
    )
    (tmp_path / "07.bsub").write_text(
        "[Script Info]\nLanguages: pl\n", encoding="utf-8"
    )

    assert preview.video_crop(tmp_path / "05.bsub") == "1440x1080+240+0"
    assert preview.video_crop(tmp_path / "06.bsub") == "640x480+0+0"
    assert preview.video_crop(tmp_path / "07.bsub") is None


def test_a_bad_video_crop_stops_the_preview(tmp_path: Path) -> None:
    path = tmp_path / "05.bsub"
    path.write_text("[Script Info]\nVideo Crop: 1440x1080\n", encoding="utf-8")

    with pytest.raises(SystemExit, match="W:H:X:Y"):
        preview.video_crop(path)


def test_includes_that_loop_end(tmp_path: Path) -> None:
    (tmp_path / "a.bsub").write_text(
        "[Script Info]\nInclude: b.bsub\n", encoding="utf-8"
    )
    (tmp_path / "b.bsub").write_text(
        "[Script Info]\nInclude: a.bsub\n", encoding="utf-8"
    )

    assert preview.video_crop(tmp_path / "a.bsub") is None
