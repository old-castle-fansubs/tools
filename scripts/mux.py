# /// script
# requires-python = ">=3.13"
# dependencies = [
#     "ass-tag-parser==2.5.0",
#     "fonttools==4.68.0",
#     "pysubs2==1.9.1",
# ]
#
# [tool.uv]
# exclude-newer = "2026-11-25T00:00:00Z"
# # our own package, released after the cutoff and without dependencies
# exclude-newer-package = { ass-tag-parser = "2026-12-24T00:00:00Z" }
# ///
"""Mux an episode into a release.

    mux mako 05 -v 2
    mux 05 -v 2        (from the show's subs directory)

With a SLUG, mux works in ~/oc/subs/SLUG ($OC_SUBS) and moves the release
to ~/oc/releases/SLUG ($OC_RELEASES) when it is done; EP may leave out the
leading zeros there. With EP alone it works in the current directory and
leaves the release there.

Picks up source/EP.* as the video and every file here named EP, EP-* or
*-EP as a subtitle track: English first, then Polish, then the rest by
language. A .bsub file (bubblesub2's multilingual format) gives a track
for each language it has that mux knows, exported by bubblesub2 itself
-- line breaks and scripted effects baked in -- from the checkout that
$OC_BUBBLESUB2 names (the justfile defaults it to
~/work/priv/bubblesub2). The fonts the subtitles use are attached, from
the fonts repo next to this one ($OC_FONTS) and nowhere else: a font
missing there stops the mux, after offering to copy it in when
fontconfig has it installed, so every release's fonts are in the repo.

Chapters come from [chapter] lines in the subtitles, one title per
language. A title starting with "#" is left out and one starting with "$"
becomes a hidden chapter.

The output is "[Group] Title [CRC32].mkv", or "[Group] Title - 05v2
[CRC32].mkv" from version 2 on: Group from the subtitles' Group field
(default OldCastle), Title from the English subtitles (the Polish ones if
there are none) and CRC32 the checksum of the file. mkvmerge runs in its
deterministic mode, so remuxing the same inputs gives the same file and
the same name.

Needs mkvtoolnix and ffprobe.
"""

import argparse
import contextlib
import itertools
import os
import re
import shelve
import shlex
import shutil
import subprocess
import sys
import tempfile
import zlib
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

import ass_tag_parser
import fontTools.ttLib as font_tools
import pysubs2


def ms_to_str(ms: int) -> str:
    return pysubs2.time.ms_to_str(ms, fractions=True)


def pairwise(source: Iterable[Any]) -> Iterable[Any]:
    "s -> (s0,s1), (s1,s2), (s2, s3), ..."
    a, b = itertools.tee(source)
    next(b, None)
    return zip(a, b, strict=False)


TT_NAME_ID_FONT_FAMILY = 1
TT_NAME_ID_FULL_NAME = 4
TT_NAME_ID_TYPOGRAPHIC_FAMILY = 16
TT_PLATFORM_MICROSOFT = 3


def xdg_dir(name: str, default: str) -> Path:
    return Path(os.environ.get(name) or Path.home() / default)


SHELVE_PATH = xdg_dir("XDG_CACHE_HOME", ".cache") / "oc-tools.dat"
# the fonts a release carries come from here: the oc fonts repo, a sibling
# of this one
FONTS_REPO = Path(
    os.environ.get("OC_FONTS")
    or Path(__file__).resolve().parent.parent.parent / "fonts"
)
FONT_SUFFIXES = {".ttf", ".otf", ".ttc"}


KNOWN_LANGUAGES = ("en", "pl", "ro", "nl", "ja")


def get_iso_639_2_lang_code(lang: str) -> str:
    lang = lang.lower().replace("_", "-")
    if lang in {"en", "eng", "en-us"}:
        return "eng"
    if lang in {"pl", "pol", "pl-pl"}:
        return "pol"
    if lang in {"ro", "ro-ro"}:
        return "rum"
    if lang in {"nl", "nl-nl"}:
        return "dut"
    if lang in {"ja", "jpn", "ja-jp"}:
        return "jpn"
    raise ValueError(f"unknown language {lang}")


def single(source: Iterable[Any]) -> Any:
    unique = set(source)
    if len(unique) != 1:
        raise ValueError("expected unique value")
    return next(iter(unique))


@dataclass
class Subtitles:
    path: Path
    info: dict[str, str]
    styles: dict[str, Any]
    lines: list[Any]

    @staticmethod
    def from_path(path: Path) -> "Subtitles":
        subs = pysubs2.SSAFile.load(path)
        return Subtitles(
            path=path,
            info=dict(subs.info),
            styles=subs.styles,
            lines=list(subs),
        )

    @property
    def language(self) -> str:
        return get_iso_639_2_lang_code(self.info.get("Language", "en_US"))


@dataclass
class Video:
    path: Path
    length: int

    @staticmethod
    def from_path(path: Path) -> "Video":
        return Video(path=path, length=Video.get_video_length(path))

    @staticmethod
    def get_video_length(path: Path) -> int:
        status = subprocess.run(
            [
                "ffprobe",
                "-i",
                str(path),
                "-show_entries",
                "format=duration",
                "-v",
                "quiet",
                "-of",
                "default=noprint_wrappers=1:nokey=1",
            ],
            stdout=subprocess.PIPE,
            check=True,
        )
        if status.returncode != 0:
            raise RuntimeError("Error while getting video length")
        return int(float(status.stdout.decode().strip()) * 1000)


@dataclass
class StyleInfo:
    family: str
    weight: int
    is_italic: bool

    def __hash__(self) -> int:
        return hash((self.family, self.weight, self.is_italic))


@dataclass
class ChapterTitle:
    text: str
    language: str


@dataclass
class Chapter:
    start_time: int
    end_time: int
    is_hidden: bool
    titles: list[ChapterTitle]


@dataclass
class Font:
    names: list[str]
    is_bold: bool
    is_italic: bool

    @staticmethod
    def from_path(font_path: Path) -> "Font":
        font = font_tools.TTFont(font_path)
        names: list[str] = []

        for record in font["name"].names:
            if (
                record.nameID
                in {
                    TT_NAME_ID_FONT_FAMILY,
                    TT_NAME_ID_FULL_NAME,
                    TT_NAME_ID_TYPOGRAPHIC_FAMILY,
                }
                and record.platformID == TT_PLATFORM_MICROSOFT
            ):
                names.append(record.string.decode("utf-16-be"))

        fs_selection: int = cast(Any, font["OS/2"]).fsSelection
        return Font(
            names=names,
            is_bold=bool(fs_selection & (1 << 5)),
            is_italic=bool(fs_selection & 1),
        )


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "show",
        metavar="[SLUG] EP",
        nargs="+",
        help="episode, as in source/EP.*",
    )
    parser.add_argument(
        "-v",
        "--version",
        type=int,
        default=1,
        help="release version (default 1)",
    )
    return parser.parse_args()


def subtitle_args(subs: list[Subtitles]) -> list[str]:
    """mkvmerge arguments adding `subs`, with one default track: English
    if there is one, the first otherwise (mkvmerge alone marks them all)."""
    default = next((sub for sub in subs if sub.language == "eng"), None)
    if default is None and subs:
        default = subs[0]
    args: list[str] = []
    for sub in subs:
        flag = "yes" if sub is default else "no"
        args.extend(
            [
                "--language",
                f"0:{sub.language}",
                "--default-track-flag",
                f"0:{flag}",
                str(sub.path),
            ]
        )
    return args


def mux(
    title: str,
    video: Video,
    subs: list[Subtitles],
    chapters_path: Path | None,
    font_paths: set[Path],
    output_path: Path,
) -> None:
    mux_args = [
        "mkvmerge",
        "--deterministic",
        title,
        "--title",
        title,
        "-o",
        str(output_path),
        str(video.path),
    ]

    mux_args.extend(subtitle_args(subs))

    if chapters_path:
        mux_args.extend(["--chapters", str(chapters_path)])

    for font_path in sorted(font_paths):
        mux_args.extend(
            [
                "--attachment-mime-type",
                "application/x-truetype-font",
                "--attach-file",
                str(font_path),
            ]
        )

    status = subprocess.run(mux_args, check=True)
    if status.returncode != 0:
        raise RuntimeError("Error while muxing")


def get_title(subs: Subtitles) -> str:
    return subs.info["Title"]


def get_group_name(subs: Subtitles) -> str:
    return subs.info.get("Group", "OldCastle").replace(" & ", "-")


def get_chapters(subs: list[Subtitles], video: Video) -> Iterable[Chapter]:
    lines: dict[int, dict[str, str]] = {}
    for sub in subs:
        for line in sub.lines:
            if line.name == "[chapter]":
                title = "".join(
                    chunk.text
                    for chunk in ass_tag_parser.parse_ass(line.text)
                    if isinstance(chunk, ass_tag_parser.AssText)
                )
                if line.start not in lines:
                    lines[line.start] = {}
                lines[line.start][sub.language] = title

    lines[video.length] = {}

    for (start_time, titles), (end_time, _) in pairwise(lines.items()):
        if any(text.startswith("#") for lang, text in titles.items()):
            continue
        if any(text.startswith("$") for lang, text in titles.items()):
            titles = {lang: text[1:] for lang, text in titles.items()}
            is_hidden = True
        else:
            is_hidden = False

        yield Chapter(
            start_time=start_time,
            end_time=end_time,
            is_hidden=is_hidden,
            titles=[
                ChapterTitle(language=language, text=text)
                for (language, text) in titles.items()
            ],
        )


def create_chapters_file(chapters: Iterable[Chapter]) -> Path | None:
    chapters = list(chapters)
    if not chapters:
        return None
    chapters_path = Path("chapters.tmp")
    with chapters_path.open("w", encoding="utf-8") as handle:
        handle.write('<?xml version="1.0" encoding="UTF-8"?>\n')
        handle.write('<!DOCTYPE Chapters SYSTEM "matroskachapters.dtd">\n')
        handle.write("<Chapters>\n")
        handle.write("\t<EditionEntry>\n")
        handle.write("\t\t<EditionFlagDefault>1</EditionFlagDefault>\n")
        handle.write("\t\t<EditionFlagOrdered>1</EditionFlagOrdered>\n")
        handle.write("\t\t<EditionFlagHidden>0</EditionFlagHidden>\n")
        for chapter in chapters:
            handle.write("\t\t<ChapterAtom>\n")
            handle.write(
                f"\t\t\t<ChapterTimeStart>{ms_to_str(chapter.start_time)}</ChapterTimeStart>\n"
                f"\t\t\t<ChapterTimeEnd>{ms_to_str(chapter.end_time)}</ChapterTimeEnd>\n"
                f"\t\t\t<ChapterFlagEnabled>{True:d}</ChapterFlagEnabled>\n"
                f"\t\t\t<ChapterFlagHidden>{chapter.is_hidden:d}</ChapterFlagHidden>\n"
            )
            for title in chapter.titles:
                handle.write(
                    "\t\t\t<ChapterDisplay>\n"
                    f"\t\t\t\t<ChapterString>{title.text}</ChapterString>\n"
                    f"\t\t\t\t<ChapterLanguage>{title.language}</ChapterLanguage>\n"
                    "\t\t\t</ChapterDisplay>\n"
                )
            handle.write("\t\t</ChapterAtom>\n")
        handle.write("\t</EditionEntry>\n")
        handle.write("</Chapters>")
    return chapters_path


def bold_to_weight(value: int | bool) -> int:
    if value is True or value == 1:
        return 700
    if value is False or value == 0:
        return 400
    assert isinstance(value, int)
    return value


def get_used_font_styles(subs: Subtitles) -> Iterable[StyleInfo]:
    style_name_to_style_info = {
        style_name: StyleInfo(
            style.fontname, bold_to_weight(style.bold), style.italic
        )
        for style_name, style in subs.styles.items()
    }

    used_font_styles = set()
    for i, line in enumerate(subs.lines):
        if line.is_comment:
            continue

        style_info = style_name_to_style_info[line.style]
        try:
            used_font_styles.add(style_info)
        except KeyError:
            print(f"Invalid style at line #{i + 1}: {line.style}")

        weight = style_info.weight
        is_italic = style_info.is_italic

        try:
            ass_line = ass_tag_parser.parse_ass(line.text)
        except ass_tag_parser.errors.BaseError:
            # tags libass takes but the parser doesn't (a \t or \fade
            # starting before the line, as cut-up effects have): the fonts
            # it names are all that matter here
            used_font_styles.update(
                StyleInfo(name.strip(), weight, is_italic)
                for name in re.findall(r"\\fn([^\\}]+)", line.text)
                if name.strip()
            )
            continue

        for ass_item in ass_line:
            if isinstance(ass_item, ass_tag_parser.AssTagBold):
                if ass_item.enabled is not None:
                    weight = 700 if ass_item.enabled else 400
                elif ass_item.weight is not None:
                    weight = ass_item.weight
                else:
                    weight = style_info.weight
            elif isinstance(ass_item, ass_tag_parser.AssTagItalic):
                if ass_item.enabled is not None:
                    is_italic = ass_item.enabled
                else:
                    is_italic = style_info.is_italic
            elif (
                isinstance(ass_item, ass_tag_parser.AssTagFontName)
                and ass_item.name is not None
            ):
                used_font_styles.add(
                    StyleInfo(ass_item.name, weight, is_italic)
                )

        used_font_styles.add(
            StyleInfo(
                family=style_info.family, weight=weight, is_italic=is_italic
            )
        )

    return used_font_styles


def get_fonts(font_paths: Iterable[Path]) -> dict[Path, Font]:
    with shelve.open(str(SHELVE_PATH)) as cache:
        fonts: dict[Path, Font] = {}
        for font_path in font_paths:
            cache_key = "font-" + str(font_path.resolve())
            font = cast(Font, cache.get(cache_key, None))
            if not font:
                try:
                    font = Font.from_path(font_path)
                except Exception:
                    continue
                cache[cache_key] = font
            fonts[font_path] = font
        return fonts


def best_font(
    style: StyleInfo, fonts: dict[Path, Font]
) -> tuple[int, Path] | None:
    """The font of `style`'s family that best fits its weight and slant,
    with how many of the two it fits (2: both; else libass fakes the rest)."""
    candidates = [
        (
            (font.is_bold == (style.weight > 400))
            + (font.is_italic == style.is_italic),
            path,
        )
        for path, font in fonts.items()
        if style.family.lower() in (name.lower() for name in font.names)
    ]
    return max(
        candidates, key=lambda item: (item[0], str(item[1])), default=None
    )


def installed_fonts(family: str) -> dict[Path, Font]:
    """The fonts fontconfig has installed for `family`."""
    try:
        result = subprocess.run(
            ["fc-list", "--format", "%{file}\\n", f":family={family}"],
            capture_output=True,
            text=True,
            check=True,
        )
    except (OSError, subprocess.CalledProcessError):
        return {}
    return get_fonts(Path(line) for line in result.stdout.splitlines() if line)


def ask(question: str) -> bool:
    if not sys.stdin.isatty():
        return False
    return input(f"{question} [y/N] ").strip().lower() == "y"


def resolve_fonts(
    used_font_styles: Iterable[StyleInfo],
    repo: Path,
    installed: Callable[[str], dict[Path, Font]] = installed_fonts,
    confirm: Callable[[str], bool] = ask,
) -> set[Path]:
    """The fonts in `repo` for the styles used, copying in, when confirmed,
    one that fontconfig has and the repo lacks or has a worse fit of. Any
    style left without a font is an error."""
    fonts = get_fonts(
        path
        for path in sorted(repo.rglob("*"))
        if path.suffix.lower() in FONT_SUFFIXES and path.is_file()
    )
    chosen: set[Path] = set()
    missing: list[str] = []
    for style in sorted(
        set(used_font_styles), key=lambda s: (s.family, s.weight)
    ):
        label = f"({style.family}, {style.weight}, {style.is_italic})"
        found = best_font(style, fonts)
        if found is None or found[0] < 2:
            outside = best_font(style, installed(style.family))
            if outside and (found is None or outside[0] > found[0]):
                target = repo / outside[1].name
                if confirm(
                    f"{label}: not in {repo}, but installed as {outside[1]}. Copy it there?"
                ):
                    shutil.copy2(outside[1], target)
                    fonts[target] = get_fonts([target])[target]
                    found = (outside[0], target)
        if found is None:
            print(f"{label.ljust(40)} -> NOT FOUND")
            missing.append(label)
            continue
        note = (
            ""
            if found[0] == 2
            else " (no exact weight or slant; libass fakes it)"
        )
        print(f'{label.ljust(40)} -> "{found[1]}"{note}')
        chosen.add(found[1])
    if missing:
        raise RuntimeError(
            f"Fonts not in {repo}: {', '.join(missing)}. Add them there "
            "(and commit them) before muxing."
        )
    return chosen


def get_crc32(path: Path) -> int:
    checksum = 0
    with path.open("rb") as handle:
        while chunk := handle.read(1024 * 1024):
            checksum = zlib.crc32(chunk, checksum)
    return checksum


def get_file_name(group: str, title: str, version: int, crc32: int) -> str:
    if version > 1:
        # "Title - 05v2", or "Title v2" for a title without an episode
        title += f"v{version}" if title[-1:].isdigit() else f" v{version}"
    return f"[{group}] {title} [{crc32:08X}].mkv"


@contextlib.contextmanager
def header(title: str) -> Any:
    print(title)
    yield
    print()
    print()


def get_subs_paths(episode: str) -> list[Path]:
    found: list[Path] = []
    for path in Path().iterdir():
        if (
            path.stem == episode
            or path.stem.startswith(f"{episode}-")
            or path.stem.endswith(f"-{episode}")
        ):
            found.append(path)
    if not found:
        raise RuntimeError("No subs file found")
    return found


def bsub_languages(path: Path) -> list[str]:
    """The languages a .bsub file has that mux knows, from its Script
    Info's Languages."""
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.startswith("[") and line.strip() != "[Script Info]":
            break
        key, _, value = line.partition(":")
        if key.strip() == "Languages":
            codes = [code.strip() for code in value.split(",")]
            return [code for code in codes if code in KNOWN_LANGUAGES]
    return []


def bubblesub2_command(checkout: str) -> tuple[list[str], dict[str, str]]:
    """How to run bubblesub2's own code from its checkout, the way its
    `bsub` launcher does."""
    root = Path(checkout).expanduser()
    command = [
        "uv",
        "run",
        "--quiet",
        "--frozen",
        "--project",
        str(root),
        "python",
    ]
    return command, {**os.environ, "PYTHONPATH": str(root)}


def export_bsub(path: Path, output_dir: Path) -> list[Path]:
    """`path`'s languages as .ass files written by bubblesub2.export."""
    languages = bsub_languages(path)
    if not languages:
        raise RuntimeError(f"{path}: no languages to release")
    checkout = os.environ.get("OC_BUBBLESUB2")
    if not checkout:
        raise RuntimeError(
            f"{path}: set OC_BUBBLESUB2 to a bubblesub2 checkout to export it"
        )
    command, env = bubblesub2_command(checkout)
    command += ["-m", "bubblesub2.export", str(path), *languages]
    command += ["-o", str(output_dir)]
    # the scripts that bake text into drawings take the release's fonts,
    # not wherever the editor's fonts_dir setting points
    command += ["--fonts-dir", str(FONTS_REPO)]
    print("$", shlex.join(command))
    result = subprocess.run(
        command, env=env, stdout=subprocess.PIPE, text=True, check=False
    )
    if result.returncode != 0:
        raise RuntimeError(f"{path}: bubblesub2 couldn't export it")
    return [Path(line) for line in result.stdout.splitlines() if line]


def show_dir(env: str, default: str, slug: str) -> Path:
    return Path(os.environ.get(env) or Path.home() / default) / slug


def locate(slug: str, episode: str) -> tuple[Path, str, Path]:
    """Where an episode of the show `slug` is muxed, its name as the files
    there spell it, and where its release goes."""
    work_dir = show_dir("OC_SUBS", "oc/subs", slug)
    if not work_dir.is_dir():
        raise RuntimeError(f"No {work_dir}")
    names = [episode]
    if episode.isdigit():
        names += [f"{int(episode):02d}", f"{int(episode):03d}"]
    stems = {path.stem for path in (work_dir / "source").glob("*")}
    name = next((name for name in names if name in stems), None)
    if name is None:
        raise RuntimeError(f"No video file for {episode} in {work_dir}/source")
    return work_dir, name, show_dir("OC_RELEASES", "oc/releases", slug)


def get_video_path(episode: str) -> Path:
    for path in Path("source").iterdir():
        if path.stem == episode:
            return path
    raise RuntimeError("No video file found")


def sort_subs(subs: Iterable[Subtitles]) -> list[Subtitles]:
    lang_priorities = ["eng", "pol"]

    other_subs = sorted(
        (sub for sub in subs if sub.language not in lang_priorities),
        key=lambda sub: sub.language,
    )

    priority_subs = sorted(
        (sub for sub in subs if sub.language in lang_priorities),
        key=lambda sub: lang_priorities.index(sub.language),
    )

    return priority_subs + other_subs


def main() -> None:
    args = parse_args()
    version = args.version
    release_dir: Path | None = None
    match args.show:
        case [episode]:
            pass
        case [slug, episode]:
            work_dir, episode, release_dir = locate(slug, episode)
            os.chdir(work_dir)
        case _:
            raise SystemExit("mux: give [SLUG] EP")

    exported_dir = Path(tempfile.mkdtemp(prefix="mux-"))
    subs_paths: list[Path] = []
    for path in get_subs_paths(episode):
        if path.suffix == ".bsub":
            with header(f"Exporting {path}"):
                subs_paths += export_bsub(path, exported_dir)
        else:
            subs_paths.append(path)
    subs = [Subtitles.from_path(path) for path in subs_paths]
    video = Video.from_path(get_video_path(episode))

    subs = sort_subs(subs)

    with header("Collecting fonts"):
        if not FONTS_REPO.is_dir():
            raise RuntimeError(f"No fonts repo at {FONTS_REPO}")
        used_font_styles: list[StyleInfo] = list(
            sum([list(get_used_font_styles(sub)) for sub in subs], [])
        )
        source_font_paths = resolve_fonts(used_font_styles, FONTS_REPO)

    with header("Collecting chapters"):
        chapters = list(get_chapters(subs, video))
        for i, chapter in enumerate(chapters):
            flags = "-H"[chapter.is_hidden]
            print(
                f"{i:2d}. {flags} "
                f"{ms_to_str(chapter.start_time)}.."
                f"{ms_to_str(chapter.end_time)}"
            )
            for title in chapter.titles:
                print(f"  - [{title.language}] {title.text}")
        temp_chapters_path = create_chapters_file(chapters)

    with header("Collecting metadata"):
        group_name = single(map(get_group_name, subs))
        eng_subs = [sub for sub in subs if sub.language == "eng"]
        pol_subs = [sub for sub in subs if sub.language == "pol"]
        title = single(map(get_title, eng_subs if len(eng_subs) else pol_subs))

    muxed_path = Path(f"[{group_name}] {title}.muxing.mkv")
    with header("Muxing"):
        mux(
            str(title),
            video,
            subs,
            temp_chapters_path,
            source_font_paths,
            muxed_path,
        )
        if temp_chapters_path and temp_chapters_path.exists():
            temp_chapters_path.unlink()
        for path in exported_dir.iterdir():
            path.unlink()
        exported_dir.rmdir()

    with header("Naming"):
        target_path = Path(
            get_file_name(group_name, title, version, get_crc32(muxed_path))
        )
        muxed_path.rename(target_path)
        if release_dir:
            release_dir.mkdir(parents=True, exist_ok=True)
            target_path = Path(
                shutil.move(target_path, release_dir / target_path.name)
            )
        print(target_path)


if __name__ == "__main__":
    main()
