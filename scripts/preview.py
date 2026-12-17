# /// script
# requires-python = ">=3.13"
# dependencies = []
# ///
"""Play an episode in mpv with its subtitles, as mux would release them,
without muxing; run from the episode's directory.

    preview 05
    preview 05 --start=12:04

Plays source/EP.* with every file here named EP, EP-* or *-EP as a
subtitle track, English first, then Polish, then the rest. A .bsub file
gives a track for each language it has that mux knows, exported by
bubblesub2 from the checkout $OC_BUBBLESUB2 names, scripted effects
baked in, as mux does. Chapters come from the first track's [chapter]
lines, as mux makes them: a title starting with "#" is left out, and so
is one starting with "$" (a hidden chapter in the release). mpv gets the fonts repo next to this one and
$XDG_CONFIG_HOME/oc-fonts as its subtitle fonts; the system's fonts it
finds itself. Arguments after EP go to mpv.

Needs mpv.
"""

import argparse
import os
import re
import shlex
import subprocess
import tempfile
from collections.abc import Iterable
from pathlib import Path


def xdg_dir(name: str, default: str) -> Path:
    value = os.environ.get(name)
    if value and Path(value).is_absolute():
        return Path(value)
    return Path.home() / default


# the fonts mux attaches that the system doesn't know about
FONT_DIRS = [
    # the oc fonts repo, a sibling of this one
    Path(__file__).resolve().parent.parent.parent / "fonts",
    xdg_dir("XDG_CONFIG_HOME", ".config") / "oc-fonts",
]

KNOWN_LANGUAGES = ("en", "pl", "ro", "nl", "ja")
LANGUAGE_ORDER = ("en", "pl")


def get_subs_paths(episode: str) -> list[Path]:
    found = [
        path
        for path in Path().iterdir()
        if path.is_file()
        and path.suffix in {".bsub", ".ass", ".ssa", ".srt"}
        and (
            path.stem == episode
            or path.stem.startswith(f"{episode}-")
            or path.stem.endswith(f"-{episode}")
        )
    ]
    if not found:
        raise SystemExit("No subs file found")
    return found


def get_video_path(episode: str) -> Path:
    for path in Path("source").iterdir():
        if path.stem == episode:
            return path
    raise SystemExit("No video file found")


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


def export_bsub(path: Path, output_dir: Path) -> list[Path]:
    """`path`'s languages as .ass files written by bubblesub2.export."""
    languages = bsub_languages(path)
    if not languages:
        raise SystemExit(f"{path}: no languages to preview")
    checkout = os.environ.get("OC_BUBBLESUB2")
    if not checkout:
        raise SystemExit(
            f"{path}: set OC_BUBBLESUB2 to a bubblesub2 checkout to export it"
        )
    root = Path(checkout).expanduser()
    command = [
        "uv",
        "run",
        "--quiet",
        "--frozen",
        "--project",
        str(root),
        "python",
        "-m",
        "bubblesub2.export",
        str(path),
        *languages,
        "-o",
        str(output_dir),
    ]
    print("$", shlex.join(command))
    result = subprocess.run(
        command,
        env={**os.environ, "PYTHONPATH": str(root)},
        stdout=subprocess.PIPE,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        raise SystemExit(f"{path}: bubblesub2 couldn't export it")
    return [Path(line) for line in result.stdout.splitlines() if line]


def language_of(path: Path) -> str:
    """The language a subtitle file's name ends in (01-en.ass: en)."""
    return path.stem.rsplit("-", 1)[-1] if "-" in path.stem else ""


def sort_subs(paths: Iterable[Path]) -> list[Path]:
    def key(path: Path) -> tuple[int, str]:
        language = language_of(path)
        if language in LANGUAGE_ORDER:
            return LANGUAGE_ORDER.index(language), ""
        return len(LANGUAGE_ORDER), language

    return sorted(paths, key=key)


def parse_ass_time(text: str) -> int:
    """H:MM:SS.cc as ms."""
    hours, minutes, seconds = text.strip().split(":")
    return round((int(hours) * 3600 + int(minutes) * 60) * 1000) + round(
        float(seconds) * 1000
    )


def get_chapters(path: Path) -> list[tuple[int, str]]:
    """The start (ms) and title of each chapter in an .ass file: its
    [chapter] lines, override tags dropped, "#" and "$" titles left out."""
    chapters: list[tuple[int, str]] = []
    if path.suffix not in {".ass", ".ssa"}:
        return chapters
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        kind, _, rest = line.partition(":")
        if kind not in {"Dialogue", "Comment"}:
            continue
        fields = rest.strip().split(",", 9)
        if len(fields) < 10 or fields[4] != "[chapter]":
            continue
        title = re.sub(r"\{[^}]*\}", "", fields[9]).strip()
        if not title or title[0] in "#$":
            continue
        chapters.append((parse_ass_time(fields[1]), title))
    return sorted(chapters)


def ffmetadata_escape(text: str) -> str:
    return re.sub(r"([=;#\\\n])", r"\\\1", text)


def chapters_file(chapters: list[tuple[int, str]], path: Path) -> None:
    """chapters in ffmpeg's metadata format, which mpv reads."""
    out = [";FFMETADATA1"]
    ends = [start for start, _ in chapters[1:]] + [chapters[-1][0] + 1]
    for (start, title), end in zip(chapters, ends, strict=True):
        out += [
            "[CHAPTER]",
            "TIMEBASE=1/1000",
            f"START={start}",
            f"END={end}",
            f"title={ffmetadata_escape(title)}",
        ]
    path.write_text("\n".join(out) + "\n", encoding="utf-8")


def link_fonts(fonts_dir: Path) -> None:
    """Every font in FONT_DIRS, linked into fonts_dir."""
    for directory in FONT_DIRS:
        if not directory.is_dir():
            continue
        for font in directory.iterdir():
            target = fonts_dir / font.name
            if font.is_file() and not target.exists():
                target.symlink_to(font.resolve())


def mpv_command(
    video: Path,
    subs: list[Path],
    fonts_dir: Path,
    chapters: Path | None,
    extra: list[str],
) -> list[str]:
    return [
        "mpv",
        str(video),
        *(f"--sub-files-append={path}" for path in subs),
        "--sid=1",
        f"--sub-fonts-dir={fonts_dir}",
        "--embeddedfonts=no",
        *([f"--chapters-file={chapters}"] if chapters else []),
        *extra,
    ]


def parse_args() -> tuple[argparse.Namespace, list[str]]:
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("ep", help="episode, as in source/EP.*")
    return parser.parse_known_args()


def main() -> None:
    args, extra = parse_args()
    video = get_video_path(args.ep)
    with tempfile.TemporaryDirectory(prefix="preview-") as temp:
        exported_dir = Path(temp) / "subs"
        fonts_dir = Path(temp) / "fonts"
        fonts_dir.mkdir()
        subs: list[Path] = []
        for path in get_subs_paths(args.ep):
            if path.suffix == ".bsub":
                subs += export_bsub(path, exported_dir)
            else:
                subs.append(path)
        link_fonts(fonts_dir)
        subs = sort_subs(subs)
        chapters = get_chapters(subs[0]) if subs else []
        chapters_path = None
        if chapters:
            chapters_path = Path(temp) / "chapters.txt"
            chapters_file(chapters, chapters_path)
        command = mpv_command(video, subs, fonts_dir, chapters_path, extra)
        subprocess.run(command, check=False)


if __name__ == "__main__":
    main()
