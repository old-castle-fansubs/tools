import zlib
from pathlib import Path

import pysubs2
import pytest
from loader import load
from samples import ass, event, style

mux = load("mux")


def subtitles(tmp_path: Path, name: str, text: str) -> "mux.Subtitles":
    path = tmp_path / name
    path.write_text(text)
    return mux.Subtitles.from_path(path)


@pytest.mark.parametrize(
    ("lang", "code"),
    [
        ("en_US", "eng"),
        ("pl-PL", "pol"),
        ("ro", "rum"),
        ("nl_NL", "dut"),
        ("ja", "jpn"),
    ],
)
def test_iso_639_2(lang: str, code: str) -> None:
    assert mux.get_iso_639_2_lang_code(lang) == code


def test_unknown_language() -> None:
    with pytest.raises(ValueError):
        mux.get_iso_639_2_lang_code("xx")


def test_sort_subs(tmp_path: Path) -> None:
    subs = [
        subtitles(tmp_path, f"{lang}-05.ass", ass(info={"Language": lang}))
        for lang in ["ro", "ja", "pl_PL", "nl", "en_US"]
    ]
    assert [s.language for s in mux.sort_subs(subs)] == [
        "eng",
        "pol",
        "dut",
        "jpn",
        "rum",
    ]


def test_chapters(tmp_path: Path) -> None:
    def chapters(lang: str, *titles: str) -> str:
        return ass(
            *(
                event(
                    f"0:0{i}:00.00",
                    f"0:0{i}:00.00",
                    title,
                    actor="[chapter]",
                    kind="Comment",
                )
                for i, title in enumerate(titles)
            ),
            info={"Language": lang},
        )

    subs = [
        subtitles(
            tmp_path,
            "en-05.ass",
            chapters("en_US", "Opening", "$Preview", "#Skip", "Part B"),
        ),
        subtitles(
            tmp_path,
            "pl-05.ass",
            chapters("pl_PL", "Czołówka", "$Zapowiedź", "#Pomiń", "Część B"),
        ),
    ]
    video = mux.Video(path=tmp_path / "05.mkv", length=300_000)

    result = list(mux.get_chapters(subs, video))

    assert [(c.start_time, c.end_time, c.is_hidden) for c in result] == [
        (0, 60_000, False),
        (60_000, 120_000, True),
        (180_000, 300_000, False),
    ]
    assert [(t.language, t.text) for t in result[1].titles] == [
        ("eng", "Preview"),
        ("pol", "Zapowiedź"),
    ]


def test_used_font_styles(tmp_path: Path) -> None:
    subs = subtitles(
        tmp_path,
        "en-05.ass",
        ass(
            event("0:00:01.00", "0:00:02.00", r"Plain {\b1}bold{\i1} both"),
            event(
                "0:00:03.00",
                "0:00:04.00",
                r"{\fnComic Sans}Signs",
                style_name="Sign",
            ),
            event("0:00:05.00", "0:00:06.00", r"{\fnUnused}x", kind="Comment"),
            styles=[style("Default"), style("Sign", font="Impact", bold=1)],
        ),
    )
    assert set(mux.get_used_font_styles(subs)) == {
        mux.StyleInfo("Arial", 400, False),
        mux.StyleInfo("Arial", 700, True),
        mux.StyleInfo("Impact", 700, False),
        mux.StyleInfo("Comic Sans", 700, False),
    }


def test_crc32(tmp_path: Path) -> None:
    path = tmp_path / "a.mkv"
    data = bytes(range(256)) * 10_000  # more than one chunk
    path.write_bytes(data)
    assert mux.get_crc32(path) == zlib.crc32(data)


@pytest.mark.parametrize(
    ("title", "version", "name"),
    [
        ("Show - 05", 1, "[OldCastle] Show - 05 [0012ABCD].mkv"),
        ("Show - 05", 2, "[OldCastle] Show - 05v2 [0012ABCD].mkv"),
        ("Movie", 1, "[OldCastle] Movie [0012ABCD].mkv"),
        ("Movie", 3, "[OldCastle] Movie v3 [0012ABCD].mkv"),
    ],
)
def test_file_name(title: str, version: int, name: str) -> None:
    assert mux.get_file_name("OldCastle", title, version, 0x12ABCD) == name


@pytest.mark.parametrize(
    ("value", "weight"),
    [(True, 700), (False, 400), (1, 700), (0, 400), (600, 600)],
)
def test_bold_to_weight(value: int | bool, weight: int) -> None:
    assert mux.bold_to_weight(value) == weight


def test_ms_to_str() -> None:
    assert mux.ms_to_str(3_723_004) == pysubs2.time.ms_to_str(
        3_723_004, fractions=True
    )


BSUB_HEAD = (
    "[Script Info]\nTitle: Show - 01\nLanguages: ja, pl, en, xx\n\n[Events]\n"
)


def test_bsub_languages_are_the_known_ones(tmp_path: Path) -> None:
    path = tmp_path / "01.bsub"
    path.write_text(BSUB_HEAD)
    assert mux.bsub_languages(path) == ["ja", "pl", "en"]


def test_export_bsub_runs_bubblesub2(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "01.bsub"
    path.write_text(BSUB_HEAD)
    out = tmp_path / "out"
    calls: list[list[str]] = []

    def fake_run(command, env, **kwargs):  # noqa: ANN001, ANN003
        calls.append(command)
        assert env["PYTHONPATH"] == "/checkout"
        written = "".join(f"{out}/01-{lang}.ass\n" for lang in command[-7:-4])
        return mux.subprocess.CompletedProcess(command, 0, written)

    monkeypatch.setenv("OC_BUBBLESUB2", "/checkout")
    monkeypatch.setattr(mux.subprocess, "run", fake_run)

    assert mux.export_bsub(path, out) == [
        out / "01-ja.ass",
        out / "01-pl.ass",
        out / "01-en.ass",
    ]
    assert calls[0][:6] == [
        "uv",
        "run",
        "--quiet",
        "--frozen",
        "--project",
        "/checkout",
    ]
    assert calls[0][6:] == [
        "python",
        "-m",
        "bubblesub2.export",
        str(path),
        "ja",
        "pl",
        "en",
        "-o",
        str(out),
        "--fonts-dir",
        str(mux.FONTS_REPO),
    ]


def test_export_bsub_needs_a_checkout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "01.bsub"
    path.write_text(BSUB_HEAD)
    monkeypatch.delenv("OC_BUBBLESUB2", raising=False)

    with pytest.raises(RuntimeError, match="OC_BUBBLESUB2"):
        mux.export_bsub(path, tmp_path)


def test_fonts_of_lines_the_parser_refuses(tmp_path: Path) -> None:
    text = ass(
        event("0:00:00.00", "0:00:01.00", r"{\t(-300,350,\fnOther)\fnSign}x"),
    )
    styles = set(mux.get_used_font_styles(subtitles(tmp_path, "05.ass", text)))
    assert "Sign" in {style.family for style in styles}


def test_english_is_the_default_subtitle_track(tmp_path: Path) -> None:
    subs = mux.sort_subs(
        [
            subtitles(tmp_path, f"{lang}-05.ass", ass(info={"Language": lang}))
            for lang in ["ja", "pl", "en"]
        ]
    )
    assert [s.language for s in subs] == ["eng", "pol", "jpn"]
    args = mux.subtitle_args(subs)
    assert args[:5] == [
        "--language",
        "0:eng",
        "--default-track-flag",
        "0:yes",
        str(subs[0].path),
    ]
    assert args.count("0:yes") == 1
    assert args.count("0:no") == 2


def test_without_english_the_first_track_is_the_default(
    tmp_path: Path,
) -> None:
    subs = mux.sort_subs(
        [
            subtitles(tmp_path, f"{lang}-05.ass", ass(info={"Language": lang}))
            for lang in ["ja", "pl"]
        ]
    )
    args = mux.subtitle_args(subs)
    assert args[1:4] == ["0:pol", "--default-track-flag", "0:yes"]
    assert args[6:9] == ["0:jpn", "--default-track-flag", "0:no"]


@pytest.fixture(name="shows")
def fixture_shows(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("OC_SUBS", str(tmp_path / "subs"))
    monkeypatch.setenv("OC_RELEASES", str(tmp_path / "releases"))
    source = tmp_path / "subs" / "mako" / "source"
    source.mkdir(parents=True)
    (source / "01.mkv").touch()
    (source / "12.mkv").touch()
    return tmp_path


@pytest.mark.parametrize(
    ("episode", "name"), [("01", "01"), ("1", "01"), ("12", "12")]
)
def test_locate(shows: Path, episode: str, name: str) -> None:
    assert mux.locate("mako", episode) == (
        shows / "subs" / "mako",
        name,
        shows / "releases" / "mako",
    )


@pytest.mark.parametrize(
    ("slug", "episode", "error"),
    [("nope", "1", "No .*nope"), ("mako", "2", "No video file for 2")],
)
def test_locate_refuses(
    shows: Path, slug: str, episode: str, error: str
) -> None:
    with pytest.raises(RuntimeError, match=error):
        mux.locate(slug, episode)


NOTO = Path("/usr/share/fonts/noto/NotoSans-Regular.ttf")
REGULAR = mux.StyleInfo("Noto Sans", 400, False)


@pytest.fixture
def font_cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    if not NOTO.exists():
        pytest.skip("no Noto Sans")
    monkeypatch.setattr(mux, "SHELVE_PATH", tmp_path / "cache")


def test_fonts_come_from_the_repo(tmp_path: Path, font_cache: None) -> None:
    repo = tmp_path / "fonts"
    repo.mkdir()
    (repo / "noto.ttf").write_bytes(NOTO.read_bytes())

    assert mux.resolve_fonts([REGULAR], repo, installed=lambda _: {}) == {
        repo / "noto.ttf"
    }


def test_a_font_missing_everywhere_stops_the_mux(
    tmp_path: Path, font_cache: None
) -> None:
    with pytest.raises(RuntimeError, match="Noto Sans"):
        mux.resolve_fonts([REGULAR], tmp_path, installed=lambda _: {})


@pytest.mark.parametrize("copy", [True, False])
def test_an_installed_font_is_copied_in_when_confirmed(
    tmp_path: Path, font_cache: None, copy: bool
) -> None:
    repo = tmp_path / "fonts"
    repo.mkdir()
    asked: list[str] = []

    def confirm(question: str) -> bool:
        asked.append(question)
        return copy

    def resolve() -> set[Path]:
        return mux.resolve_fonts(
            [REGULAR],
            repo,
            installed=lambda family: mux.get_fonts([NOTO]),
            confirm=confirm,
        )

    if copy:
        assert resolve() == {repo / NOTO.name}
        assert (repo / NOTO.name).read_bytes() == NOTO.read_bytes()
    else:
        with pytest.raises(RuntimeError, match="Noto Sans"):
            resolve()
        assert not (repo / NOTO.name).exists()
    assert len(asked) == 1 and str(NOTO) in asked[0]
