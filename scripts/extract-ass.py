# /// script
# requires-python = ">=3.13"
# dependencies = []
# ///
"""Pull subtitles or attachments (fonts) out of a Matroska file.

  subs FILE          write a subtitle track to stdout or -o
  attachments FILE   write every attachment into -o (default: here),
                     under its own name; names stored more than once
                     are numbered in the order they are stored
                     (`oc extract-attachments FILE` for short)

Needs mkvtoolnix.
"""

import argparse
import json
import sys
from pathlib import Path
from subprocess import PIPE, run
from typing import Any


class ExtractionError(Exception):
    pass


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    subparsers = parser.add_subparsers(dest="mode", required=True)

    subs_parser = subparsers.add_parser("subs", help="extract subtitles")
    subs_parser.add_argument("source", type=Path, help="the .mkv file")
    subs_parser.add_argument(
        "-o",
        "--output",
        help="output file (default: stdout)",
        type=Path,
        default="-",
    )
    subs_parser.add_argument(
        "--track-num",
        "-t",
        help="which subtitle track, counting from 0",
        type=int,
        default=0,
    )

    attachments_parser = subparsers.add_parser(
        "attachments", help="extract attachments"
    )
    attachments_parser.add_argument("source", type=Path, help="the .mkv file")
    attachments_parser.add_argument(
        "-o", "--output", help="output directory", type=Path, default=Path(".")
    )

    return parser.parse_args()


def extract_track(source_path: Path, track_id: int) -> bytes:
    result = run(
        [
            "mkvextract",
            "tracks",
            "-r",
            "/dev/null",
            source_path,
            f"{track_id}:/dev/stdout",
        ],
        stdout=PIPE,
        check=True,
    )
    return result.stdout


def get_info(source_path: Path) -> Any:
    result = run(["mkvmerge", "-J", str(source_path)], check=True, stdout=PIPE)
    return json.loads(result.stdout.decode())


def extract_attachment(source_path: Path, attachment_id: int) -> bytes:
    result = run(
        [
            "mkvextract",
            "attachments",
            "-r",
            "/dev/null",
            source_path,
            f"{attachment_id}:/dev/stdout",
        ],
        check=True,
        stdout=PIPE,
    )
    return result.stdout


def extract_subtitles(
    source_path: Path, output_path: Path, track_num: int
) -> None:
    info = get_info(source_path)
    ass_track_ids: list[int] = [
        track["id"] for track in info["tracks"] if track["type"] == "subtitles"
    ]
    if not ass_track_ids:
        raise ExtractionError(f'no subtitles found in "{source_path}"')
    ass = extract_track(source_path, ass_track_ids[track_num]).decode()
    if str(output_path) == "-":
        print(ass, end="")
    else:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(ass)


def extract_attachments(source_path: Path, output_dir: Path) -> None:
    output_dir.mkdir(parents=True, exist_ok=True)
    info = get_info(source_path)
    if not info["attachments"]:
        raise ExtractionError(f'no attachments found in "{source_path}"')
    # the file decides the names: keep them inside the output directory
    names = [
        Path(a["file_name"]).name or "attachment" for a in info["attachments"]
    ]
    for i, (attachment, name) in enumerate(
        zip(info["attachments"], names, strict=True)
    ):
        if names.count(name) > 1:
            name = f"{i + 1}_{name}"
        target_path = output_dir / name
        target_path.write_bytes(
            extract_attachment(source_path, attachment["id"])
        )
        print(
            f'Written {target_path.stat().st_size} bytes to "{target_path}"',
            file=sys.stderr,
        )


def check_deps() -> None:
    progs = ["mkvmerge", "mkvextract"]
    for prog in progs:
        try:
            run([prog, "-h"], check=True, capture_output=True)
        except FileNotFoundError:
            raise ExtractionError(
                "please install mkvtoolnix before running this script"
            ) from None


def main() -> None:
    check_deps()
    args = parse_args()
    if args.mode == "subs":
        extract_subtitles(
            args.source.expanduser(), args.output.expanduser(), args.track_num
        )
    else:
        extract_attachments(args.source.expanduser(), args.output.expanduser())


if __name__ == "__main__":
    main()
