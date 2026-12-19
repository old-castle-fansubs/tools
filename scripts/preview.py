# /// script
# requires-python = ">=3.13"
# dependencies = [
#     "tqdm==4.70.1",
# ]
#
# [tool.uv]
# exclude-newer = "2026-11-25T00:00:00Z"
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
is one starting with "$" (a hidden chapter in the release). mpv gets the
fonts repo next to this one and $XDG_CONFIG_HOME/oc-fonts as its
subtitle fonts; the system's fonts it finds itself. A .bsub's Video
Crop (W:H:X:Y, its own or an include's) crops the picture as the editor
does. Arguments after EP go to mpv.

Ctrl+R in mpv exports the .bsub files again and reloads every subtitle
track, keeping the place and the track shown: save in bubblesub2, then
press it. Chapters stay as they were when mpv started.

Needs mpv.
"""

import argparse
import os
import re
import shlex
import subprocess
import sys
import tempfile
from collections.abc import Iterable
from pathlib import Path

from tqdm import tqdm

# what bubblesub2.export --progress says as each scripted line is done
PROGRESS_RE = re.compile(r"progress (\d+) (\d+)")
# a .bsub's Video Crop: W:H:X:Y
CROP_RE = re.compile(r"(\d+):(\d+):(\d+):(\d+)")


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


def script_info(path: Path) -> dict[str, str]:
    """The keys of a .bsub file's [Script Info]."""
    info: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.startswith("[") and line.strip() != "[Script Info]":
            break
        key, colon, value = line.partition(":")
        if colon and not line.startswith(";"):
            info.setdefault(key.strip(), value.strip())
    return info


def bsub_languages(path: Path) -> list[str]:
    """The languages a .bsub file has that mux knows, from its Script
    Info's Languages."""
    codes = [
        code.strip()
        for code in script_info(path).get("Languages", "").split(",")
    ]
    return [code for code in codes if code in KNOWN_LANGUAGES]


def video_crop(path: Path, seen: frozenset[Path] = frozenset()) -> str | None:
    """A .bsub file's Video Crop (W:H:X:Y, as detect-crop prints it), its
    own or else its includes', as mpv's --video-crop takes it (WxH+X+Y);
    None without one."""
    path = path.resolve()
    if path in seen:
        return None
    info = script_info(path)
    value = info.get("Video Crop")
    if value is not None:
        match = CROP_RE.fullmatch(value)
        if match is None:
            raise SystemExit(f"{path}: Video Crop {value!r} isn't W:H:X:Y")
        width, height, x, y = match.groups()
        return f"{width}x{height}+{x}+{y}"
    for name in info.get("Include", "").split(","):
        if name.strip():
            found = video_crop(path.parent / name.strip(), seen | {path})
            if found is not None:
                return found
    return None


def export_command(path: Path, output_dir: Path) -> list[str]:
    """How bubblesub2.export writes `path`'s languages into output_dir,
    the environment it needs included."""
    languages = bsub_languages(path)
    if not languages:
        raise SystemExit(f"{path}: no languages to preview")
    checkout = os.environ.get("OC_BUBBLESUB2")
    if not checkout:
        raise SystemExit(
            f"{path}: set OC_BUBBLESUB2 to a bubblesub2 checkout to export it"
        )
    root = Path(checkout).expanduser()
    return [
        "env",
        f"PYTHONPATH={root}",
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
        str(output_dir.resolve()),
    ]


def export_bsub(path: Path, output_dir: Path) -> list[Path]:
    """`path`'s languages as .ass files written by bubblesub2.export, with
    a progress bar over the lines its scripts make."""
    command = [*export_command(path, output_dir), "--progress"]
    print("$", shlex.join(command))
    process = subprocess.Popen(
        command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True
    )
    assert process.stdout is not None and process.stderr is not None
    with tqdm(desc=path.name, unit="line", leave=False) as bar:
        for row in process.stderr:
            match = PROGRESS_RE.fullmatch(row.strip())
            if match:
                bar.total = int(match[2])
                bar.n = int(match[1])
                bar.refresh()
            else:
                bar.write(row, end="", file=sys.stderr)
    # only the paths written: a few lines, so the pipe can't fill meanwhile
    written = process.stdout.read()
    if process.wait() != 0:
        raise SystemExit(f"{path}: bubblesub2 couldn't export it")
    return [Path(line) for line in written.splitlines() if line]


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


def lua_string(text: str) -> str:
    escaped = (
        text.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\n", "\\n")
        .replace("\r", "\\r")
    )
    return f'"{escaped}"'


RELOAD_LUA = """\
-- written by oc preview: Ctrl+R exports the subtitles again and reloads them
local exports = {%s}

local function selected_file(property)
    for _, track in ipairs(mp.get_property_native("track-list")) do
        if track.type == "sub" and track.id == mp.get_property_number(property) then
            return track["external-filename"]
        end
    end
end

local function select_file(property, path)
    for _, track in ipairs(mp.get_property_native("track-list")) do
        if track.type == "sub" and path and track["external-filename"] == path then
            mp.set_property_number(property, track.id)
            return
        end
    end
    -- setting "no" when the option already says "no" changes nothing,
    -- though sub-reload has selected a track since: go through "auto"
    mp.set_property(property, "auto")
    mp.set_property(property, "no")
end

local function reload_tracks()
    -- sub-reload adds each track again under a new id and selects it:
    -- remember what was shown by file, and show it again afterwards
    local primary = selected_file("sid")
    local secondary = selected_file("secondary-sid")
    local ids = {}
    for _, track in ipairs(mp.get_property_native("track-list")) do
        if track.type == "sub" and track.external then
            table.insert(ids, track.id)
        end
    end
    for _, id in ipairs(ids) do
        mp.commandv("sub-reload", tostring(id))
    end
    -- the main one first: a track can't be both, and the last reloaded
    -- is the main one now
    select_file("sid", primary)
    select_file("secondary-sid", secondary)
    mp.osd_message("Subtitles reloaded", 2)
end

local function export(i)
    if i > #exports then
        reload_tracks()
        return
    end
    mp.command_native_async({
        name = "subprocess",
        args = exports[i],
        playback_only = false,
        capture_stdout = true,
        capture_stderr = true,
    }, function(success, result, err)
        if not success or result.status ~= 0 then
            local why = err or (result and result.stderr) or ""
            mp.msg.error(why)
            mp.osd_message("Export failed:\\n" .. why, 10)
            return
        end
        export(i + 1)
    end)
end

mp.add_forced_key_binding("ctrl+r", "oc-preview-reload", function()
    mp.osd_message("Exporting subtitles...", 30)
    export(1)
end)
"""


def reload_script(commands: list[list[str]], path: Path) -> None:
    """The mpv script that binds Ctrl+R to running commands, then
    reloading the subtitle tracks."""
    tables = ", ".join(
        "{" + ", ".join(lua_string(arg) for arg in command) + "}"
        for command in commands
    )
    path.write_text(RELOAD_LUA % tables, encoding="utf-8")


def mpv_command(
    video: Path,
    subs: list[Path],
    fonts_dir: Path,
    chapters: Path | None,
    script: Path | None,
    extra: list[str],
    crop: str | None = None,
) -> list[str]:
    return [
        "mpv",
        str(video),
        *([f"--video-crop={crop}"] if crop else []),
        *(f"--sub-files-append={path}" for path in subs),
        "--sid=1",
        f"--sub-fonts-dir={fonts_dir}",
        "--embeddedfonts=no",
        *([f"--chapters-file={chapters}"] if chapters else []),
        *([f"--script={script}"] if script else []),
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
        exports: list[list[str]] = []
        crop = None
        for path in get_subs_paths(args.ep):
            if path.suffix == ".bsub":
                crop = crop or video_crop(path)
                subs += export_bsub(path, exported_dir)
                exports.append(export_command(path, exported_dir))
            else:
                subs.append(path)
        script = Path(temp) / "oc-preview-reload.lua"
        reload_script(exports, script)
        link_fonts(fonts_dir)
        subs = sort_subs(subs)
        chapters = get_chapters(subs[0]) if subs else []
        chapters_path = None
        if chapters:
            chapters_path = Path(temp) / "chapters.txt"
            chapters_file(chapters, chapters_path)
        command = mpv_command(
            video, subs, fonts_dir, chapters_path, script, extra, crop
        )
        subprocess.run(command, check=False)


if __name__ == "__main__":
    main()
