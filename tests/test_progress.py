from pathlib import Path

import pytest
from loader import load

progress = load("progress")

DATA = """\
# ongoing
Cuore
pl: Timing, TL, QC
en: TL, Edit, QC
 1 | xxx | xxx | x
 2 | xx  | x   |

Finished Show
en: TL
 1 | x | x
"""


@pytest.fixture(autouse=True)
def fixture_data(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "oc-progress.txt"
    path.write_text(DATA)
    monkeypatch.setattr(progress, "DATA_PATH", path)
    monkeypatch.setattr("sys.argv", ["progress"])
    return path


def test_reads_the_progress() -> None:
    cuore, finished = progress.get_progress()
    assert cuore.title == "Cuore"
    assert cuore.categories == ["pl", "en", "release"]
    assert cuore.get_category_steps("en") == ["TL", "Edit", "QC"]
    assert cuore.get_state(1, "pl", "QC") is True
    assert not cuore.get_state(2, "pl", "QC")
    assert cuore.get_state(2, "en", "TL") is True
    assert not cuore.get_state(2, "release", "Release")
    assert not cuore.finished
    assert finished.finished


def test_charts_only_ongoing(capsys: pytest.CaptureFixture[str]) -> None:
    progress.main()
    out = capsys.readouterr().out
    assert "Cuore" in out
    assert "[PL] Timing" in out
    assert "Finished Show" not in out


def test_nothing_ongoing(
    fixture_data: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    fixture_data.write_text("Done\nen: TL\n 1 | x | x\n")
    progress.main()
    assert capsys.readouterr().out == "no ongoing progress to report\n"


def test_missing_file(fixture_data: Path) -> None:
    fixture_data.unlink()
    with pytest.raises(SystemExit, match="does not exist"):
        progress.main()
