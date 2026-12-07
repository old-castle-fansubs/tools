# /// script
# requires-python = ">=3.13"
# dependencies = [
#     "colorama==0.4.6",
# ]
#
# [tool.uv]
# exclude-newer = "2026-11-25T00:00:00Z"
# ///
"""Chart the progress of the ongoing projects.

Reads $XDG_CONFIG_HOME/oc-progress.txt (~/.config/oc-progress.txt). Each
project is a title line, a line per language listing the steps its
episodes go through, then a line per episode marking the finished steps
with x, and the last column says whether the episode is released. Lines
starting with # are comments.

    Ai no Gakkou Cuore Monogatari
    pl: Timing, TL, QC
    en: TL, Edit, QC
     1 | xxx | xxx | x
     2 | xx  | x   |

Projects with every episode released are left out.
"""

import argparse
import os
import sys
from collections import OrderedDict
from collections.abc import Iterable
from pathlib import Path
from typing import Any

import colorama


def xdg_dir(name: str, default: str) -> Path:
    return Path(os.environ.get(name) or Path.home() / default)


DATA_PATH = xdg_dir("XDG_CONFIG_HOME", ".config") / "oc-progress.txt"


def uniq(source: Iterable[Any]) -> list[Any]:
    return list(OrderedDict.fromkeys(source))


def split(source: str, delim: str) -> list[str]:
    return list(map(str.strip, source.split(delim)))


class AnimeProgress:
    def __init__(
        self, title: str, episodes: dict[tuple[int, str, str], bool]
    ) -> None:
        self.title = title
        self.episodes = episodes

        self.min_episode = min(
            episode for episode, category, state in self.episodes.keys()
        )
        self.max_episode = max(
            episode for episode, category, state in self.episodes.keys()
        )
        self.categories = uniq(
            category for episode, category, state in self.episodes.keys()
        )
        self.category_steps = {
            category: uniq(
                state
                for episode, episode_category, state in self.episodes.keys()
                if category == episode_category
            )
            for category in self.categories
        }

        self.finished = all(
            self.get_state(episode, category="release", step="Release")
            for episode in range(self.min_episode, self.max_episode + 1)
        )

    def get_category_steps(self, category: str) -> list[str]:
        return self.category_steps.get(category) or []

    def get_state(self, episode: int, category: str, step: str) -> bool | None:
        return self.episodes.get((episode, category, step), None)


def get_progress() -> Iterable[AnimeProgress]:
    with DATA_PATH.open("r", encoding="utf-8") as handle:
        lines = [
            line
            for line in map(str.strip, handle)
            if line and not line.startswith("#")
        ]

        while lines:
            title = lines.pop(0)

            category_steps_map: dict[str, list[str]] = {}

            while lines and "|" not in lines[0]:
                category_line = lines.pop(0)
                category, steps_line = split(category_line, ":")
                category_steps_map[category] = split(steps_line, ",")
            category_steps_map["release"] = ["Release"]

            episode_states: dict[tuple[int, str, str], bool] = {}
            while lines and "|" in lines[0]:
                state_line = lines.pop(0)

                episode_str, *category_state_lines = split(state_line, "|")
                episode = int(episode_str)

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

            yield AnimeProgress(title=title, episodes=episode_states)


def get_step_title(step: str, category: str) -> str:
    if category == "release":
        return "Release"
    return f"[{category.upper()}] {step}"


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
            print("\N{BLACK SQUARE}", end="")
        else:
            print(colorama.Fore.BLACK, end="")
            print("\N{WHITE SQUARE}", end="")
        if idx % 5 == 4:
            print(" ", end="")
        if idx % 10 == 9:
            print(" ", end="")
    print(colorama.Style.RESET_ALL)


def print_progress(progress: list[AnimeProgress]) -> None:
    if not progress:
        print("no ongoing progress to report")
        return

    longest_title = max(
        max((len(anime.title), len(get_step_title(step, category))))
        for anime in progress
        for category in anime.categories
        for step in anime.get_category_steps(category)
    )

    for anime in progress:
        print_progress_header(anime, longest_title)

        for category in anime.categories:
            for step in anime.get_category_steps(category):
                print_progress_step(anime, category, step, longest_title)

        print()


def main() -> None:
    argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    ).parse_args()
    if not DATA_PATH.exists():
        sys.exit(f"{DATA_PATH} does not exist, see --help")
    progress = list(get_progress())
    ongoing_progress = [anime for anime in progress if not anime.finished]
    print_progress(ongoing_progress)


if __name__ == "__main__":
    main()
