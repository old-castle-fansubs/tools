# /// script
# requires-python = ">=3.13"
# dependencies = [
#     "ass-parser==1.0",
#     "ass-tag-parser==2.5.0",
# ]
#
# [tool.uv]
# exclude-newer = "2026-11-25T00:00:00Z"
# # our own package, released after the cutoff and without dependencies
# exclude-newer-package = { ass-tag-parser = "2026-12-24T00:00:00Z" }
# ///
"""Print the dialogue of .ass files as plain text, for spell checking.

One event per line, with tags stripped and line breaks turned into spaces.
Lines whose actor starts with "[" ([chapter], [karaoke], ...) are left out.
"""

import argparse
from pathlib import Path

from ass_parser import read_ass
from ass_tag_parser import ass_to_plaintext


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("source", type=Path, nargs="+", help=".ass files")
    return parser.parse_args()


def main() -> None:
    args = parse_args()

    for source in args.source:
        if not source.exists():
            raise RuntimeError(f'File "{source}" does not exist.')

        ass_file = read_ass(source)
        for event in ass_file.events:
            if not event.actor.startswith("["):
                print(ass_to_plaintext(event.text).replace("\n", " "))


if __name__ == "__main__":
    main()
