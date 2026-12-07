import io
from pathlib import Path

import pytest
from loader import load
from samples import ass, event, style

strip_cc = load("strip-cc")

CAPTIONS = ass(
    event("0:00:01.00", "0:00:02.00", "(エンリコ)おはよう｡"),
    event("0:00:01.00", "0:00:02.00", "えんりこ", style_name="Rubi"),
    event("0:00:03.00", "0:00:04.00", r"{\an8}≪ 先生 ➡\N本当 です か！。"),
    event("0:00:05.00", "0:00:06.00", "＜はい＞・・・"),
    styles=[style("Default"), style("Rubi")],
)


def run(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    *argv: str,
) -> str:
    monkeypatch.setattr("sys.argv", ["strip-cc", *argv])
    strip_cc.main()
    return capsys.readouterr().out


def test_strips_captions(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    path = tmp_path / "ja.ass"
    path.write_text(CAPTIONS)
    assert (
        run(monkeypatch, capsys, str(path))
        == "おはよう。\n先生\n本当ですか！\nはい\n"
    )


def test_reads_stdin(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr("sys.stdin", io.StringIO(CAPTIONS))
    assert run(monkeypatch, capsys, "-").startswith("おはよう。\n")
