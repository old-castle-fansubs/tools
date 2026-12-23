import os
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


def test_toggle_rewrites_only_that_episode(fixture_data: Path) -> None:
    lines = progress.read_lines()
    cuore, _ = progress.parse(lines)

    cuore.toggle(lines, 2, "pl", "QC")
    cuore.toggle(lines, 2, "release", "Release")
    progress.write_lines(lines)

    text = fixture_data.read_text()
    assert " 1 | xxx | xxx | x\n" in text  # untouched, as written
    assert " 2 | xxx | x.. | x\n" in text
    assert text.startswith("# ongoing\n")
    (reread, _) = progress.get_progress()
    assert reread.get_state(2, "pl", "QC") is True


def moved(keys: list[tuple[str, int | None]], start: tuple[int, int] = (0, 0)):
    cursor = progress.Cursor(*start)
    for key, count in keys:
        assert cursor.move(
            key, count, rows=20, columns=48, project_starts=[0, 8, 14]
        )
    return cursor.row, cursor.column


def test_vim_motions_with_counts() -> None:
    assert moved([("j", 5), ("l", 5)]) == (5, 5)
    assert moved([("w", None)]) == (0, 5)
    assert moved([("w", 2)], (0, 3)) == (0, 10)
    assert moved([("b", None)], (0, 7)) == (0, 5)
    assert moved([("b", None)], (0, 5)) == (0, 0)
    assert moved([("e", None)], (0, 0)) == (0, 4)
    assert moved([("e", None)], (0, 4)) == (0, 9)
    assert moved([("$", None)], (3, 7)) == (3, 47)
    assert moved([("0", None)], (3, 7)) == (3, 0)
    assert moved([("|", 12)]) == (0, 11)
    assert moved([("G", None)]) == (19, 0)
    assert moved([("G", 4)]) == (3, 0)
    assert moved([("gg", None)], (9, 2)) == (0, 2)
    assert moved([("k", 50), ("h", 50)], (3, 3)) == (0, 0)  # clamped


def test_tab_cycles_between_shows() -> None:
    assert moved([("\t", None)], (3, 0)) == (8, 0)
    assert moved([("\t", None)], (15, 0)) == (0, 0)  # wraps
    assert moved([("KEY_BTAB", None)], (3, 0)) == (14, 0)
    assert moved([("}", None)], (3, 0)) == (8, 0)
    assert moved([("{", None)], (9, 0)) == (8, 0)


def test_unknown_key_is_not_a_motion() -> None:
    assert not progress.Cursor().move("z", None, 3, 3, [0])


def test_reload_keeps_what_was_written_meanwhile(fixture_data: Path) -> None:
    chart = progress.load_chart()
    cursor = progress.Cursor(row=4, column=1)  # Cuore [EN] Edit, episode 2
    # another editor adds a step to the file
    fixture_data.write_text(
        DATA.replace("pl: Timing, TL, QC", "pl: Raw, Timing, TL, QC")
        .replace(" 1 | xxx |", " 1 | xxxx |")
        .replace(" 2 | xx  |", " 2 | .xx  |")
    )
    os.utime(fixture_data, (0, chart.mtime + 10))

    fresh = progress.reload_if_changed(chart, cursor)

    assert fresh is not chart
    anime, category, step = fresh.rows[cursor.row]
    assert (anime.title, category, step) == ("Cuore", "en", "Edit")
    assert fresh.rows[0][2] == "Raw"
