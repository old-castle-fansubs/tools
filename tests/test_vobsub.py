from datetime import timedelta
from pathlib import Path

import pytest
from loader import load

vobsub = load("vobsub")

IDX = """\
# VobSub index file, v7 (do not modify this line!)
size: 720x480
org: 0, 0
scale: 100%, 100%
alpha: 100%
smooth: OFF
fadein/out: 50, 50
palette: 000000, ffffff, 808080, ff0000, 00ff00, 0000ff, 000000, 000000, 000000, 000000, 000000, 000000, 000000, 000000, 000000, 000000
forced subs: OFF
langidx: 0
id: en, index: 0
timestamp: 00:00:01:500, filepos: 000000000
timestamp: 01:02:03:004, filepos: 00000a800
"""


def test_analyze_idx(tmp_path: Path) -> None:
    path = tmp_path / "subs.idx"
    path.write_text(IDX)
    idx = vobsub.analyze_idx(path)
    assert (idx.width, idx.height) == (720, 480)
    assert idx.scale_x == 1.0
    assert idx.smooth is False
    assert (idx.fade_in, idx.fade_out) == (50, 50)
    assert len(idx.palette) == 16
    assert str(idx.palette[3]) == "FF0000"
    assert [item.timestamp for item in idx.items] == [
        timedelta(seconds=1, milliseconds=500),
        timedelta(hours=1, minutes=2, seconds=3, milliseconds=4),
    ]
    assert [item.file_pos for item in idx.items] == [0, 0xA800]


@pytest.mark.parametrize(
    ("parse", "text"),
    [
        (vobsub.vobsub_bool, "maybe"),
        (vobsub.vobsub_float, "1.5"),
        (vobsub.vobsub_color, "nope"),
    ],
)
def test_refuses_bad_values(parse: object, text: str) -> None:
    with pytest.raises(ValueError):
        parse(text)  # type: ignore[operator]


def test_needs_idx_or_sub(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "sys.argv",
        ["vobsub", str(tmp_path / "x.mkv"), "-o", str(tmp_path / "x.ass")],
    )
    with pytest.raises(ValueError, match="not an .idx or .sub"):
        vobsub.main()
