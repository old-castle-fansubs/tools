# /// script
# requires-python = ">=3.13"
# dependencies = [
#     "numpy==2.3.4",
# ]
#
# [tool.uv]
# exclude-newer = "2026-11-25T00:00:00Z"
# ///
"""Print the colour of a spot in a video, frame by frame, as ASS tags.

Averages a box around X,Y (in the video's own pixels, --size wide and
high) in every frame from START to END and prints \\t tags to paste into
a line's override block: one \\t(ms,ms+1,\\1c&HBBGGRR&) per frame whose
colour changes, the ms counted from --line-start (default START) and
falling halfway before the frame, where subtitle events change. With
--list it prints the colours as [(ms, "&HBBGGRR&"), ...] instead, for a
postprocess call.

Pick a spot inside a stroke of the burned-in text, where its colour is
flat, so the subtitle can follow that text through a fade. With --match,
every sample is scaled channel by channel so the first one becomes that
colour: the subtitle keeps its own colour and follows how the burned-in
text changes from there, without a jump where the samples begin.

For what a blending mode ASS lacks would make of the video, --overlay
averages each pixel as white laid over it in overlay mode would turn it
(a channel under half doubles, one over half goes white), and
--skip-white leaves out pixels at least that bright in every channel
(0-1), such as burned-in white text in the box:

  sample-color source/01-src.mkv 0:00:06.798 0:00:10.000 1350 420 \\
      --size 580x200 --overlay --skip-white 0.8 --list

  sample-color source/01-src.mkv 0:00:55.150 0:00:57.220 835 680 \\
      --line-start 0:00:51.468 --match "&HFEE3E6&"

Needs ffmpeg.
"""

import argparse
import re
import subprocess
from collections.abc import Iterator, Sequence
from pathlib import Path

import numpy as np


def parse_time(text: str) -> int:
    """H:MM:SS.mmm, M:SS.mmm or seconds, as ms."""
    seconds = 0.0
    for part in text.split(":"):
        seconds = seconds * 60 + float(part)
    return round(seconds * 1000)


def ass_color(rgb: Sequence[float]) -> str:
    r, g, b = (min(255, max(0, round(value))) for value in rgb)
    return f"&H{b:02X}{g:02X}{r:02X}&"


def parse_color(text: str) -> tuple[int, int, int]:
    """&HBBGGRR& (alpha and the ampersands optional) as RGB."""
    digits = text.strip("&").removeprefix("H").removeprefix("h")
    value = int(digits, 16) & 0xFFFFFF
    return value & 0xFF, (value >> 8) & 0xFF, value >> 16


def matched(
    frames: Sequence[tuple[int, tuple[float, float, float]]],
    color: tuple[int, int, int],
) -> list[tuple[int, tuple[float, float, float]]]:
    """frames scaled per channel so the first one's colour is color."""
    first = frames[0][1]
    scale = [
        want / max(have, 1) for want, have in zip(color, first, strict=True)
    ]
    return [
        (time, (rgb[0] * scale[0], rgb[1] * scale[1], rgb[2] * scale[2]))
        for time, rgb in frames
    ]


def parse_size(text: str) -> tuple[int, int]:
    """N or WxH, in pixels."""
    width, _, height = text.lower().partition("x")
    return int(width), int(height or width)


def overlay_white(rgb: np.ndarray) -> np.ndarray:
    """What white laid over rgb (0-255) in overlay mode makes of it."""
    return np.where(rgb < 128, 2 * rgb, 255.0)


def average(
    pixels: bytes, overlay: bool = False, skip_white: float | None = None
) -> tuple[float, float, float]:
    rgb = np.frombuffer(pixels, np.uint8).reshape(-1, 3).astype(np.float64)
    if skip_white is not None:
        kept = rgb[(rgb < skip_white * 255).any(axis=1)]
        rgb = kept if len(kept) else rgb
    if overlay:
        rgb = overlay_white(rgb)
    r, g, b = rgb.mean(axis=0)
    return float(r), float(g), float(b)


def sample(
    video: Path,
    start: int,
    end: int,
    x: int,
    y: int,
    size: tuple[int, int],
    matrix: str,
    overlay: bool = False,
    skip_white: float | None = None,
) -> Iterator[tuple[int, tuple[float, float, float]]]:
    """Each frame's time (ms) and the average RGB of the box."""
    width, height = size
    result = subprocess.run(
        [
            "ffmpeg",
            "-hide_banner",
            "-nostats",
            "-copyts",
            "-ss",
            f"{start / 1000:.3f}",
            "-to",
            f"{end / 1000:.3f}",
            "-i",
            video,
            "-an",
            "-sn",
            "-vf",
            f"scale=in_color_matrix={matrix}:in_range=tv,format=rgb24,"
            f"crop={width}:{height}:{x - width // 2}:{y - height // 2},"
            "showinfo",
            "-f",
            "rawvideo",
            "-",
        ],
        capture_output=True,
        check=True,
    )
    times = [
        round(float(match.group(1)) * 1000)
        for match in re.finditer(rb"pts_time:\s*([0-9.]+)", result.stderr)
    ]
    frame = width * height * 3
    for i, time in enumerate(times):
        pixels = result.stdout[i * frame : (i + 1) * frame]
        if len(pixels) == frame and start <= time < end:
            yield time, average(pixels, overlay, skip_white)


def to_offsets(
    frames: Sequence[tuple[int, tuple[float, float, float]]],
    line_start: int,
) -> list[tuple[int, str]]:
    """Each frame's colour, from halfway before it, counted from
    line_start (never before it)."""
    if len(frames) > 1:
        step = (frames[-1][0] - frames[0][0]) / (len(frames) - 1)
    else:
        step = 0
    return [
        (max(0, round(time - step / 2 - line_start)), ass_color(rgb))
        for time, rgb in frames
    ]


def tags(pairs: Sequence[tuple[int, str]]) -> str:
    """The colours as \\t tags, skipping frames that change nothing."""
    out = []
    previous = None
    for ms, color in pairs:
        if color != previous:
            out.append(f"\\t({ms},{ms + 1},\\1c{color})")
        previous = color
    return "".join(out)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("video", type=Path)
    parser.add_argument("start", type=parse_time, help="first frame's time")
    parser.add_argument("end", type=parse_time, help="sample up to here")
    parser.add_argument("x", type=int, help="the spot, in video pixels")
    parser.add_argument("y", type=int)
    parser.add_argument(
        "--size",
        type=parse_size,
        default=(11, 11),
        help="the box averaged, N or WxH pixels (default: 11)",
    )
    parser.add_argument(
        "--overlay",
        action="store_true",
        help="average what white in overlay mode makes of each pixel",
    )
    parser.add_argument(
        "--skip-white",
        type=float,
        help="leave out pixels at least this bright in every channel (0-1)",
    )
    parser.add_argument(
        "--list",
        action="store_true",
        help='print [(ms, "&HBBGGRR&"), ...] instead of \\t tags',
    )
    parser.add_argument(
        "--line-start",
        type=parse_time,
        help="count the ms from here, the line's start (default: START)",
    )
    parser.add_argument(
        "--match",
        type=parse_color,
        help="scale the samples so the first is this colour (&HBBGGRR&)",
    )
    parser.add_argument(
        "--matrix",
        default="bt709",
        help="the video's YCbCr matrix, as the .bsub's (default: bt709)",
    )
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    frames = list(
        sample(
            args.video,
            args.start,
            args.end,
            args.x,
            args.y,
            args.size,
            args.matrix,
            args.overlay,
            args.skip_white,
        )
    )
    if not frames:
        raise SystemExit("No frames between START and END")
    if args.match is not None:
        frames = matched(frames, args.match)
    line_start = args.start if args.line_start is None else args.line_start
    pairs = to_offsets(frames, line_start)
    if args.list:
        print(
            "[" + ", ".join(f'({ms}, "{color}")' for ms, color in pairs) + "]"
        )
    else:
        print(tags(pairs))


if __name__ == "__main__":
    main()
