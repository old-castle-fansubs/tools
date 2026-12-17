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
