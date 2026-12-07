# /// script
# requires-python = ">=3.13"
# dependencies = [
#     "ass-parser==1.0",
#     "gitpython==3.2.1",
# ]
#
# [tool.uv]
# exclude-newer = "2026-11-25T00:00:00Z"
# ///
"""Compare .ass files line by line, ready to paste as an errata list.

Lines are matched by text, timing and style, and each difference is
reported as a changed, removed, added or retimed line, numbered as in the
old file. Line breaks (\\N) count as spaces unless you pass -n.

  files OLD NEW   compare two files; exits with 1 if they differ
  dir OLD NEW     compare every .ass in OLD with the file of the same name
                  in NEW; files missing from NEW are reported on stderr
  git [COMMIT]    compare the .ass files COMMIT (default HEAD) changed
                  against its parent, under an "Episode NN" heading taken
                  from the first number in each file name
"""

import argparse
import re
import sys
from collections import deque
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path

from ass_parser import AssEvent, AssFile, read_ass


def first[T](source: Iterator[T]) -> T | None:
    return next(source, None)


def last[T](source: Iterator[T]) -> T | None:
    tail = deque(source, maxlen=1)
    return tail[0] if tail else None


@dataclass
class LineRemoved:
    event: AssEvent

    @property
    def sort_key(self) -> int:
        return self.event.number

    def __str__(self) -> str:
        return (
            f"Line #{self.event.number}\n"
            f"    {self.event.text} →\n"
            "    Removed\n"
        )


@dataclass
class LineChangedText:
    old_event: AssEvent
    new_event: AssEvent

    @property
    def sort_key(self) -> int:
        return self.old_event.number

    def __str__(self) -> str:
        return (
            f"Line #{self.old_event.number}\n"
            f"    {self.old_event.text} →\n"
            f"    {self.new_event.text}\n"
        )


@dataclass
class LineChangedTime:
    old_event: AssEvent
    new_event: AssEvent

    @property
    def sort_key(self) -> int:
        return self.old_event.number

    def __str__(self) -> str:
        return f"Line #{self.old_event.number}\n    Fixed timing\n"


@dataclass
class LineAdded:
    after_event: AssEvent | None
    before_event: AssEvent | None
    new_event: AssEvent

    @property
    def sort_key(self) -> int:
        if self.after_event:
            return self.after_event.number
        if self.before_event:
            return self.before_event.number - 1
        return -1

    def __str__(self) -> str:
        if self.after_event and self.before_event:
            where = (
                f"Between line #{self.after_event.number} "
                f"and #{self.before_event.number}"
            )
        elif self.after_event:
            where = f"After #{self.after_event.number}"
        elif self.before_event:
            where = f"Before #{self.before_event.number}"
        else:
            where = "???"
        return f"{where}\n    Missing line →\n    {self.new_event.text}\n"


type Change = LineRemoved | LineChangedText | LineChangedTime | LineAdded


def collect_changes(old: AssFile, new: AssFile) -> list[Change]:
    changes: list[Change] = []
    handled: list[AssEvent] = []

    for event1 in old.events:
        if event2 := first(
            event
            for event in new.events
            if event1.text == event.text
            and event1.start == event.start
            and event1.end == event.end
            and event1.style_name == event.style_name
        ):
            pass
        elif event2 := first(
            event
            for event in new.events
            if event1.text == event.text
            and event1.style_name == event.style_name
        ):
            changes.append(LineChangedTime(event1, event2))
        elif event2 := first(
            event
            for event in new.events
            if event1.start == event.start
            and event1.end == event.end
            and event1.style_name == event.style_name
        ):
            changes.append(LineChangedText(event1, event2))
        else:
            changes.append(LineRemoved(event1))

        if event2:
            handled.append(event2)

    sorted_old_events = sorted(old.events, key=lambda event: event.start)
    for event2 in new.events:
        if event2 in handled:
            continue
        changes.append(
            LineAdded(
                last(e for e in sorted_old_events if e.start < event2.start),
                first(e for e in sorted_old_events if e.start >= event2.start),
                event2,
            )
        )

    return sorted(changes, key=lambda change: change.sort_key)


def load(source: Path | str, keep_newlines: bool) -> AssFile:
    ass_file = read_ass(source)
    if not keep_newlines:
        for event in ass_file.events:
            event.text = event.text.replace(r"\N", " ")
    return ass_file


def print_changes(changes: Iterable[Change]) -> None:
    for change in changes:
        print(change)


def diff_files(args: argparse.Namespace) -> int:
    changes = collect_changes(
        load(args.old, args.keep_newlines), load(args.new, args.keep_newlines)
    )
    print_changes(changes)
    return 1 if changes else 0


def diff_dir(args: argparse.Namespace) -> int:
    for old_path in sorted(args.old.iterdir(), key=lambda path: path.name):
        if old_path.suffix != ".ass" or not old_path.is_file():
            continue

        new_path = args.new / old_path.name
        if not new_path.exists():
            print(f"{old_path}: {new_path} does not exist", file=sys.stderr)
            continue

        changes = collect_changes(
            load(old_path, args.keep_newlines),
            load(new_path, args.keep_newlines),
        )
        if changes:
            print(f"{old_path}: {new_path} differs", file=sys.stderr)
        if not args.quiet:
            print_changes(changes)
    return 0


def diff_git(args: argparse.Namespace) -> int:
    import git

    repo = git.Repo(search_parent_directories=True)
    commit = repo.commit(args.commit)
    diff_index = repo.commit(f"{args.commit}^").diff(commit)

    for diff_item in diff_index.iter_change_type("M"):
        assert diff_item.a_path and diff_item.a_blob and diff_item.b_blob
        if not diff_item.a_path.endswith(".ass"):
            continue

        name = Path(diff_item.a_path).name
        match = re.search(r"(\d+)", name)
        if not match:
            raise ValueError(f"cannot infer episode number from {name}")
        header = f"Episode {int(match.group(1)):02d}"
        print(header)
        print("-" * len(header))
        print()

        old_text = diff_item.a_blob.data_stream.read().decode("utf-8")
        new_text = diff_item.b_blob.data_stream.read().decode("utf-8")
        print_changes(
            collect_changes(
                load(old_text, args.keep_newlines),
                load(new_text, args.keep_newlines),
            )
        )
    return 0


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "-n",
        dest="keep_newlines",
        action="store_true",
        help="keep \\N line breaks instead of turning them into spaces",
    )
    subparsers = parser.add_subparsers(dest="mode", required=True)

    files = subparsers.add_parser("files", help="compare two files")
    files.add_argument("old", type=Path, help="the file before the changes")
    files.add_argument("new", type=Path, help="the file after the changes")
    files.set_defaults(func=diff_files)

    dirs = subparsers.add_parser("dir", help="compare two directories")
    dirs.add_argument("old", type=Path, help="the directory before")
    dirs.add_argument("new", type=Path, help="the directory after")
    dirs.add_argument(
        "-q",
        "--quiet",
        action="store_true",
        help="only name the files that differ",
    )
    dirs.set_defaults(func=diff_dir)

    commits = subparsers.add_parser("git", help="compare a git commit")
    commits.add_argument(
        "commit", nargs="?", default="HEAD", help="the commit (default HEAD)"
    )
    commits.set_defaults(func=diff_git)

    return parser.parse_args()


def main() -> None:
    args = parse_args()
    sys.exit(args.func(args))


if __name__ == "__main__":
    main()
