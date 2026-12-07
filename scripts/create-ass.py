# /// script
# requires-python = ">=3.13"
# dependencies = [
#     "ass-parser==1.0",
# ]
#
# [tool.uv]
# exclude-newer = "2026-11-25T00:00:00Z"
# ///
"""Start an .ass file for a new episode and print it to stdout.

Pass the episode's video and any finished .ass files to borrow from, such
as the previous episode:

    create-ass source/05.mkv en-04.ass > en-05.ass

The video becomes the Video File and Audio File, and its chapters become
[chapter] comment lines. The .ass files lend their script info (but for
their own Video File, Audio File and Title) and styles,
and their song lines (styles starting with opening, ending, op, ed, lyrics
or karaoke) and lines whose actor starts with "[" ([karaoke], ...).

Needs mkvtoolnix.
"""

import argparse
import re
import sys
from collections.abc import Iterable
from copy import copy
from pathlib import Path
from subprocess import PIPE, run
from xml.etree import ElementTree

from ass_parser import AssEvent, AssFile, read_ass, write_ass

# what belongs to the episode an .ass file was made for, not to the series
EPISODE_INFO = {"Video File", "Audio File", "Title"}


def str_to_ms(text: str) -> int:
    """Convert `[-][HH:]MM:SS.mmm[...]` to milliseconds."""
    match = re.fullmatch(
        r"(?P<sign>[+-])?(?:(?P<h>\d+):)?(?P<m>\d\d):(?P<s>\d\d)"
        r"\.(?P<ms>\d\d\d)\d*",
        text.strip(),
    )
    if not match:
        raise ValueError(f'invalid time format: "{text}"')
    ret = (
        (int(match["h"] or 0) * 60 + int(match["m"])) * 60 + int(match["s"])
    ) * 1000 + int(match["ms"])
    return -ret if match["sign"] == "-" else ret


VIDEO_EXTENSIONS = {".mkv", ".mp4"}
ASS_EXTENSIONS = {".ass"}


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "source",
        type=Path,
        nargs="+",
        help="the video and .ass files to start from",
    )
    parser.add_argument(
        "-C",
        "--no-chapters",
        dest="copy_chapters",
        action="store_false",
        help="don't copy any chapters from video files",
    )
    parser.add_argument(
        "-S",
        "--no-styles",
        dest="copy_styles",
        action="store_false",
        help="don't copy any styles from subtitle files",
    )
    parser.add_argument(
        "-E",
        "--no-events",
        dest="copy_events",
        action="store_false",
        help="don't copy any events from subtitle files",
    )
    return parser.parse_args()


def extract_chapters(source_path: Path) -> Iterable[AssEvent]:
    out = run(
        ["mkvextract", source_path, "chapters", "-"], stdout=PIPE, check=True
    ).stdout
    if not out:
        return

    try:
        xml = ElementTree.fromstring(out)
    except ElementTree.ParseError:
        print(
            f'Warning: no chapters found in "{source_path}"', file=sys.stderr
        )
        return

    for chapter_atom in xml.iter("ChapterAtom"):
        title = chapter_atom.findtext(".//ChapterString", "")
        start = chapter_atom.findtext(".//ChapterTimeStart", "")
        yield AssEvent(
            start=str_to_ms(start),
            end=str_to_ms(start),
            text=title,
            actor="[chapter]",
            is_comment=True,
        )


def main() -> None:
    args = parse_args()

    ass_file = AssFile()
    for source in args.source:
        if not source.exists():
            raise RuntimeError(f'File "{source}" does not exist.')

        if source.suffix in VIDEO_EXTENSIONS:
            ass_file.script_info.update(
                {"Video File": str(source), "Audio File": str(source)}
            )
            if ass_file.script_info.get("PlayResY") is None:
                ass_file.script_info["PlayResY"] = "288"

            if args.copy_chapters:
                for event in extract_chapters(source):
                    ass_file.events.append(event)

        elif source.suffix in ASS_EXTENSIONS:
            other_ass_file = read_ass(source)
            ass_file.script_info.update(
                (key, value)
                for key, value in other_ass_file.script_info.items()
                if key not in EPISODE_INFO
            )

            if args.copy_events:
                for event in other_ass_file.events:
                    if event.style_name.lower().startswith(
                        ("opening", "ending", "op", "ed", "lyrics", "karaoke")
                    ) or event.actor.startswith("["):
                        ass_file.events.append(copy(event))

            if args.copy_styles:
                ass_file.styles.clear()
                for style in other_ass_file.styles:
                    ass_file.styles.append(copy(style))

        else:
            raise RuntimeError(f'Don\'t know what to do with "{source}".')

    write_ass(ass_file, sys.stdout)


if __name__ == "__main__":
    main()
