# /// script
# requires-python = ">=3.13"
# dependencies = [
#     "colorama==0.4.6",
# ]
#
# [tool.uv]
# exclude-newer = "2026-11-25T00:00:00Z"
# ///
"""Chart and edit the progress of the ongoing projects.

Reads $XDG_CONFIG_HOME/oc-progress.txt (~/.config/oc-progress.txt). Each
project is a title line, a line per language listing the steps its
episodes go through, then a line per episode marking the finished steps
with x (and the rest with .), and the last column says whether the
episode is released. Lines starting with # are comments.

    Ai no Gakkou Cuore Monogatari
    pl: Timing, TL, QC
    en: TL, Edit, QC
     1 | xxx | xxx | x
     2 | xx. | x.. | .

Projects with every episode released are left out.

In a terminal it opens an editor of that chart: arrows or hjkl move,
space (or x, enter) flips a step and saves the file at once, q quits.
--print, or output that isn't a terminal, prints the chart instead.
"""

import argparse
import curses
import locale
import os
import sys
from collections import OrderedDict
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import colorama


def xdg_dir(name: str, default: str) -> Path:
    return Path(os.environ.get(name) or Path.home() / default)


DATA_PATH = xdg_dir("XDG_CONFIG_HOME", ".config") / "oc-progress.txt"
DONE, TODO = "\N{BLACK SQUARE}", "\N{WHITE SQUARE}"


def uniq(source: Iterable[Any]) -> list[Any]:
    return list(OrderedDict.fromkeys(source))


def split(source: str, delim: str) -> list[str]:
    return list(map(str.strip, source.split(delim)))


class AnimeProgress:
    def __init__(
        self,
        title: str,
        episodes: dict[tuple[int, str, str], bool],
        category_steps: dict[str, list[str]] | None = None,
        lines: dict[int, int] | None = None,
    ) -> None:
        self.title = title
        self.episodes = episodes
        # which line of the file each episode is on
        self.lines = lines or {}

        self.min_episode = min(
            episode for episode, category, state in self.episodes.keys()
        )
        self.max_episode = max(
            episode for episode, category, state in self.episodes.keys()
        )
        self.category_steps = category_steps or {
            category: uniq(
                state
                for episode, episode_category, state in self.episodes.keys()
                if category == episode_category
            )
            for category in uniq(
                category for episode, category, state in self.episodes.keys()
            )
        }
        self.categories = list(self.category_steps)

    @property
    def finished(self) -> bool:
        return all(
            self.get_state(episode, category="release", step="Release")
            for episode in range(self.min_episode, self.max_episode + 1)
        )

    @property
    def rows(self) -> list[tuple[str, str]]:
        """(category, step) for each row of the chart."""
        return [
            (category, step)
            for category in self.categories
            for step in self.get_category_steps(category)
        ]

    def get_category_steps(self, category: str) -> list[str]:
        return self.category_steps.get(category) or []

    def get_state(self, episode: int, category: str, step: str) -> bool | None:
        return self.episodes.get((episode, category, step), None)

    def episode_line(self, episode: int) -> str:
        """The file's line for `episode`, as its state stands."""
        cells = [
            "".join(
                "x" if self.get_state(episode, category, step) else "."
                for step in self.get_category_steps(category)
            )
            for category in self.categories
        ]
        return " | ".join([f"{episode:2d}", *cells])

    def toggle(
        self, lines: list[str], episode: int, category: str, step: str
    ) -> None:
        """Flip a step of `episode`, and its line in `lines`."""
        key = (episode, category, step)
        self.episodes[key] = not self.episodes.get(key, False)
        lines[self.lines[episode]] = self.episode_line(episode)


def read_lines() -> list[str]:
    return DATA_PATH.read_text(encoding="utf-8").splitlines()


def write_lines(lines: list[str]) -> None:
    temp = DATA_PATH.with_name(DATA_PATH.name + ".tmp")
    temp.write_text("\n".join(lines) + "\n", encoding="utf-8")
    temp.replace(DATA_PATH)


def parse(lines: list[str]) -> list[AnimeProgress]:
    numbered = [
        (number, line.strip())
        for number, line in enumerate(lines)
        if line.strip() and not line.strip().startswith("#")
    ]
    projects = []
    while numbered:
        _, title = numbered.pop(0)

        category_steps_map: dict[str, list[str]] = {}
        while numbered and "|" not in numbered[0][1]:
            _, category_line = numbered.pop(0)
            category, steps_line = split(category_line, ":")
            category_steps_map[category] = split(steps_line, ",")
        category_steps_map["release"] = ["Release"]

        episode_states: dict[tuple[int, str, str], bool] = {}
        episode_lines: dict[int, int] = {}
        while numbered and "|" in numbered[0][1]:
            number, state_line = numbered.pop(0)

            episode_str, *category_state_lines = split(state_line, "|")
            episode = int(episode_str)
            episode_lines[episode] = number

            for (category, category_steps), category_state in zip(
                category_steps_map.items(),
                category_state_lines,
                strict=False,
            ):
                for step, char in zip(
                    category_steps, category_state, strict=False
                ):
                    episode_states[episode, category, step] = (
                        char.lower() == "x"
                    )

        projects.append(
            AnimeProgress(
                title=title,
                episodes=episode_states,
                category_steps=category_steps_map,
                lines=episode_lines,
            )
        )
    return projects


def get_progress() -> list[AnimeProgress]:
    return parse(read_lines())


def get_step_title(step: str, category: str) -> str:
    if category == "release":
        return "Release"
    return f"[{category.upper()}] {step}"


def cell_offset(idx: int) -> int:
    """Where episode `idx` (0-based) sits after the row title: a gap
    every 5 episodes, two every 10."""
    return idx + idx // 5 + idx // 10


def print_progress_header(anime: AnimeProgress, longest_title: int) -> None:
    title = anime.title.ljust(longest_title)
    for episode in range(anime.min_episode, anime.max_episode + 1):
        idx = episode - anime.min_episode
        if idx % 10 == 0:
            title += " " + str(episode).ljust(12)
    print(title.strip())


def print_progress_step(
    anime: AnimeProgress, category: str, step: str, longest_title: int
) -> None:
    if category.upper() == "PL":
        print(colorama.Style.BRIGHT + colorama.Fore.RED, end="")
    elif category.upper() == "EN":
        print(colorama.Style.BRIGHT + colorama.Fore.GREEN, end="")
    elif category.lower() == "release":
        print(colorama.Style.BRIGHT + colorama.Fore.BLUE, end="")
    else:
        print(colorama.Style.RESET_ALL, end="")
    print(
        get_step_title(step, category).ljust(longest_title),
        end=" ",
    )

    for episode in range(anime.min_episode, anime.max_episode + 1):
        idx = episode - anime.min_episode
        if anime.get_state(episode, category, step):
            print(colorama.Style.BRIGHT + colorama.Fore.GREEN, end="")
            print(DONE, end="")
        else:
            print(colorama.Fore.BLACK, end="")
            print(TODO, end="")
        if idx % 5 == 4:
            print(" ", end="")
        if idx % 10 == 9:
            print(" ", end="")
    print(colorama.Style.RESET_ALL)


def longest_title_of(progress: list[AnimeProgress]) -> int:
    return max(
        max((len(anime.title), len(get_step_title(step, category))))
        for anime in progress
        for category, step in anime.rows
    )


def print_progress(progress: list[AnimeProgress]) -> None:
    if not progress:
        print("no ongoing progress to report")
        return

    longest_title = longest_title_of(progress)

    for anime in progress:
        print_progress_header(anime, longest_title)

        for category, step in anime.rows:
            print_progress_step(anime, category, step, longest_title)

        print()


# keys that take a count before them, vim-style: a motion, or x
GROUP = 5


@dataclass
class Cursor:
    """Where the editor's cursor is: a row of the chart (every project's
    rows, top to bottom) and an episode (0-based) of that row's project."""

    row: int = 0
    column: int = 0

    def move(
        self,
        key: str,
        count: int | None,
        rows: int,
        columns: int,
        project_starts: list[int],
    ) -> bool:
        """Apply the motion `key` (vim's, with an optional count); whether
        it was one. `columns` is how many episodes the current row has."""
        n = count or 1
        last_row, last_column = rows - 1, columns - 1
        match key:
            case "h" | "KEY_LEFT":
                self.column -= n
            case "l" | "KEY_RIGHT":
                self.column += n
            case "k" | "KEY_UP":
                self.row -= n
            case "j" | "KEY_DOWN":
                self.row += n
            case "w":
                self.column = (self.column // GROUP + n) * GROUP
            case "b":
                start = self.column // GROUP * GROUP
                steps = n - 1 if self.column > start else n
                self.column = start - steps * GROUP
            case "e":
                end = self.column // GROUP * GROUP + GROUP - 1
                steps = n if self.column >= end else n - 1
                self.column = end + steps * GROUP
            case "0" | "^" | "KEY_HOME":
                self.column = 0
            case "$" | "KEY_END":
                self.column = last_column
            case "|":
                self.column = n - 1
            case "G":
                self.row = last_row if count is None else count - 1
            case "gg":
                self.row = n - 1
            case "\t" | "KEY_BTAB":
                # cycle through the shows, wrapping around
                here = sum(start <= self.row for start in project_starts) - 1
                step = -1 if key == "KEY_BTAB" else 1
                self.row = project_starts[
                    (here + step * n) % len(project_starts)
                ]
            case "}":
                later = [start for start in project_starts if start > self.row]
                self.row = later[min(n, len(later)) - 1] if later else last_row
            case "{":
                earlier = [
                    start for start in project_starts if start < self.row
                ]
                self.row = earlier[-min(n, len(earlier))] if earlier else 0
            case _:
                return False
        self.row = max(0, min(self.row, last_row))
        self.column = max(0, min(self.column, last_column))
        return True


def init_colors() -> dict[str, int]:
    """The editor's colors, from the 256-color palette when the terminal
    has it; curses attributes by name."""
    curses.use_default_colors()
    rich = curses.COLORS >= 256
    palette = {
        # name: (256-color foreground, fallback, background or -1)
        "done": (114, curses.COLOR_GREEN, -1),
        "todo": (239, curses.COLOR_WHITE, -1),
        "ja": (117, curses.COLOR_CYAN, -1),
        "pl": (210, curses.COLOR_RED, -1),
        "en": (150, curses.COLOR_GREEN, -1),
        "release": (111, curses.COLOR_BLUE, -1),
        "title": (223, curses.COLOR_YELLOW, -1),
        "muted": (244, curses.COLOR_WHITE, -1),
        "cursor_done": (16, curses.COLOR_BLACK, 114),
        "cursor_todo": (16, curses.COLOR_BLACK, 245),
    }
    attrs = {}
    for pair, (name, (fg, fallback, bg)) in enumerate(
        palette.items(), start=1
    ):
        if not rich:
            bg = {114: curses.COLOR_GREEN, 245: curses.COLOR_WHITE}.get(bg, bg)
        curses.init_pair(pair, fg if rich else fallback, bg)
        attrs[name] = curses.color_pair(pair)
    if not rich:
        attrs["todo"] |= curses.A_DIM
        attrs["muted"] |= curses.A_DIM
    return attrs


@dataclass
class Chart:
    """The file as the editor shows it."""

    mtime: float
    lines: list[str]
    projects: list[AnimeProgress]
    # every row of every project, top to bottom
    rows: list[tuple[AnimeProgress, str, str]]
    # the first row of each project
    project_starts: list[int]
    # the screen's lines: a project's title, its rows (by index), a blank
    drawn: list[AnimeProgress | int | None]


def load_chart() -> Chart:
    mtime = DATA_PATH.stat().st_mtime
    lines = read_lines()
    projects = [anime for anime in parse(lines) if not anime.finished]
    rows = [
        (anime, category, step)
        for anime in projects
        for category, step in anime.rows
    ]
    project_starts = [
        next(idx for idx, entry in enumerate(rows) if entry[0] is project)
        for project in projects
    ]
    drawn: list[AnimeProgress | int | None] = []
    for project in projects:
        drawn.append(project)
        drawn.extend(
            idx for idx, entry in enumerate(rows) if entry[0] is project
        )
        drawn.append(None)
    return Chart(mtime, lines, projects, rows, project_starts, drawn)


def reload_if_changed(chart: Chart, cursor: "Cursor") -> Chart:
    """The file again if something else changed it, keeping the cursor
    on the same show and step where they still exist."""
    if DATA_PATH.stat().st_mtime == chart.mtime:
        return chart
    anime, category, step = chart.rows[cursor.row]
    fresh = load_chart()
    if not fresh.rows:
        return chart
    cursor.row = next(
        (
            idx
            for idx, (other, other_category, other_step) in enumerate(
                fresh.rows
            )
            if (other.title, other_category, other_step)
            == (anime.title, category, step)
        ),
        min(cursor.row, len(fresh.rows) - 1),
    )
    return fresh


def edit_progress(screen: curses.window) -> None:
    """The chart as an editor: move vim-style, flip a step, saved at once.
    The file is read again whenever it changes, so nothing written to it
    meanwhile is lost."""
    curses.curs_set(0)
    colors = init_colors()

    chart = load_chart()
    if not chart.rows:
        return
    cursor = Cursor()
    count = ""
    pending = ""
    message = (
        "hjkl w b e 0 $ gg G { } move (with counts), tab cycles shows, "
        "space flips, q quits"
    )

    while True:
        chart = reload_if_changed(chart, cursor)
        rows, drawn = chart.rows, chart.drawn
        width = longest_title_of(chart.projects) + 2
        anime, category, step = rows[cursor.row]
        episodes = list(range(anime.min_episode, anime.max_episode + 1))
        cursor.column = min(cursor.column, len(episodes) - 1)

        screen_height, screen_width = screen.getmaxyx()
        height = screen_height - 1
        cursor_y = drawn.index(cursor.row)
        top = max(0, min(cursor_y - height // 2, len(drawn) - height))

        screen.erase()
        for y, item in enumerate(drawn[top : top + height]):
            if isinstance(item, AnimeProgress):
                screen.addstr(
                    y, 0, item.title, colors["title"] | curses.A_BOLD
                )
                for idx in range(
                    0, item.max_episode - item.min_episode + 1, 10
                ):
                    screen.addstr(
                        y,
                        width + cell_offset(idx),
                        str(item.min_episode + idx),
                        colors["muted"],
                    )
                if item is anime:
                    # the cursor's episode, over its column
                    number = str(episodes[cursor.column])
                    screen.addstr(
                        y,
                        width + cell_offset(cursor.column),
                        number,
                        colors["title"] | curses.A_BOLD,
                    )
            elif isinstance(item, int):
                project, row_category, row_step = rows[item]
                label = colors.get(row_category, colors["muted"])
                if item == cursor.row:
                    label |= curses.A_BOLD
                screen.addstr(
                    y, 0, get_step_title(row_step, row_category), label
                )
                for idx, episode in enumerate(
                    range(project.min_episode, project.max_episode + 1)
                ):
                    done = project.get_state(episode, row_category, row_step)
                    if item == cursor.row and idx == cursor.column:
                        attr = colors["cursor_done" if done else "cursor_todo"]
                    else:
                        attr = colors["done" if done else "todo"]
                    screen.addstr(
                        y,
                        width + cell_offset(idx),
                        DONE if done else TODO,
                        attr,
                    )
        status = (
            f"{anime.title} #{episodes[cursor.column]:02d} "
            f"{get_step_title(step, category)}  ·  {count}{pending}{message}"
        )
        screen.addstr(height, 0, status[: screen_width - 1], colors["muted"])
        screen.refresh()

        key = screen.get_wch()
        key = curses.keyname(key).decode() if isinstance(key, int) else key
        if key in ("q", "\x1b"):
            if not (count or pending):
                return
            count = pending = ""
            continue
        if key.isdigit() and (count or key != "0") and not pending:
            count += key
            continue
        if pending == "g" and key == "g":
            key = "gg"
        elif key == "g":
            pending = "g"
            continue
        pending = ""
        number = int(count) if count else None
        count = ""
        if key in (" ", "x", "\n", "KEY_ENTER"):
            # whatever was written to the file meanwhile, flip on top of it
            chart = reload_if_changed(chart, cursor)
            anime, category, step = chart.rows[cursor.row]
            for offset in range(number or 1):
                if cursor.column + offset < len(episodes):
                    anime.toggle(
                        chart.lines,
                        episodes[cursor.column + offset],
                        category,
                        step,
                    )
            write_lines(chart.lines)
            chart.mtime = DATA_PATH.stat().st_mtime
            message = "saved"
        elif cursor.move(
            key, number, len(rows), len(episodes), chart.project_starts
        ):
            message = ""


def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--print", action="store_true", help="print the chart, don't edit it"
    )
    args = parser.parse_args()
    if not DATA_PATH.exists():
        sys.exit(f"{DATA_PATH} does not exist, see --help")
    if args.print or not (sys.stdin.isatty() and sys.stdout.isatty()):
        progress = get_progress()
        print_progress([anime for anime in progress if not anime.finished])
        return
    locale.setlocale(locale.LC_ALL, "")
    curses.wrapper(edit_progress)


if __name__ == "__main__":
    main()
