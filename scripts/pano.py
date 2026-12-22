# /// script
# requires-python = ">=3.13"
# dependencies = [
#     "av==19.0.2",
#     "numpy==2.5.5",
#     "opencv-python-headless==5.1.0.95",
# ]
#
# [tool.uv]
# exclude-newer = "2026-11-25T00:00:00Z"
# ///
"""Find camera pans in a video and stitch each into a panorama.

Scans VIDEO small and grey for runs of frames that keep moving one way
(cuts, zooms, fades and dissolves end a run), then stitches each pan
from a few full-size frames at the offsets found: seams cut around what
moves, each pixel from one frame. Diagonal pans use every frame and keep
their black corners. Where layers slide apart (parallax), the median of
many frames gives a clean background plate instead. Blurred or busy
pans are skipped unless --force.

Writes shot-VIDEO-TIME-pano.jpg to -o, TIME being where the pan starts;
plates the cels still smudge go to smudged/ in it.

  pano source/04.mkv -o pano/
  pano source/04.mkv --start 0:05:00 --end 0:06:00 --list
"""

import argparse
import math
import re
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from time import sleep

import av
import cv2
import numpy as np

# width of the frames the scan compares
SCAN_WIDTH = 384
# a step shorter than this, in scan pixels, counts as a still frame
STILL = 0.75
# the most still steps a pan may hold before it ends
MAX_HOLD = 4
# the median grey difference, of 255, at which two aligned frames stop
# being the same picture
MAX_DIFF = 10.0
# the least spread of grey, of 255, a frame needs to be measured
MIN_CONTRAST = 3.0
# how much of the frame two steps must share to be compared at all
MIN_SHARED = 0.3
# a pan has to go at least this much of its path in one direction
MIN_STRAIGHTNESS = 0.7
# how sharply frames laid side by side fade into each other: higher
# keeps each to its middle, with a shorter cross-fade
FADE_POWER = 2.0
# a pan that goes this far across for how far it goes along is diagonal,
# and every one of its frames is used
DIAGONAL = 1 / 3
DIAGONAL_FRAMES = 120
# a diagonal pan keeps its black corners only where cutting them off
# would keep less than this much of it, across or along
KEEP_CORNERS = 0.8
# the scale seams between frames are found at
SEAM_SCALE = 0.25
# how far either side of a seam frames are compared, and how much a
# pixel may differ there before it counts against the seam
SEAM_RING = np.ones((7, 7), np.uint8)
SEAM_DIFF = 40
# past this much of a seam disagreeing, as where layers slide apart,
# hugin's warp is tried instead
SEAM_MISMATCH = 0.2
# a pan whose frames differ no more than this has nothing moving to
# ghost, and goes to hugin first, whose warp joins layers that slide
# apart, as a palm before a bay
HUGIN_BELOW = 0.05
# how far apart, as a share of the frame, frames handed to hugin are
HUGIN_GAP = 0.5
# a pan whose frames grow or shrink this much over its course zooms,
# which no shift can stitch; measured between ZOOM_FRAMES of them, at
# ZOOM_WIDTH, from at least ZOOM_MATCHES features
MAX_ZOOM = 0.1
ZOOM_FRAMES = 8
ZOOM_WIDTH = 480
ZOOM_MATCHES = 20
# how many pixels, roughly, frames fade over across a seam: too few to
# show a moving cel through another
FEATHER = 1.5
# masks found at SEAM_SCALE grow this much each way at full size, so
# rounding leaves no gap between neighbours; where they overlap, the
# first wins
GROW = np.ones((2 * round(1 / SEAM_SCALE) + 1,) * 2, np.uint8)
# past this many frames, the cut runs between this many of them, and the
# rest only fill the edges those leave
DENSE = 12
# the longest break, in seconds, that a pan is joined across
JOIN_GAP = 3.0
# how much of what two frames used share may differ before the picture
# counts as changing: a dissolve, or animation too busy to stitch
MAX_DIFFERENT = 0.35
# the same, for frames hugin finds nothing to join by
MAX_DIFFERENT_UNHELD = 0.25
# parallax: frames apart that layers are measured over, how far apart
# two layers' speeds are (scan pixels a frame, or a share of the speed,
# whichever is more), how strong the weaker
# must be against the stronger, and in how much of the pan both show
LAYER_GAP = 4
# the most of the frame a pan may go between the frames compared
LAYER_REACH = 0.25
LAYER_APART = 0.75
LAYER_APART_SHARE = 0.15
LAYER_WEIGHT = 0.1
LAYER_SHARE = 1 / 4
# a background plate: how far, of 255, a frame may be from the median
# and still agree with it, and how much of the plate may be left where
# fewer than half the frames agree, as cels never moved off it, before
# the plate is said to be smudged
PLATE_AGREE = 24
MAX_COVERED = 0.03
# how often to try writing a file a network mount turns away
WRITE_TRIES = 5
# the stitcher that hugin does the work in, and how much of the length
# the frames lie along its panorama must keep
STITCH_PANO = "stitch-pano"
HUGIN_SHARE = 0.8
# frames a median takes
MEDIAN_FRAMES = 24
# a frame whose edges along the pan are this much fainter than across
# it is smeared by motion blur
BLUR_RATIO = 0.75


@dataclass
class Crop:
    x: int
    y: int
    w: int
    h: int

    def scaled(self, sx: float, sy: float) -> "Crop":
        return Crop(
            round(self.x * sx),
            round(self.y * sy),
            round(self.w * sx),
            round(self.h * sy),
        )

    def apply(self, img: np.ndarray) -> np.ndarray:
        return img[self.y : self.y + self.h, self.x : self.x + self.w]


@dataclass
class Step:
    """How far the picture moved between a frame and the one before."""

    time: float
    dx: float
    dy: float
    ok: bool
    # the frame, small and grey, as the scan compared it
    img: np.ndarray | None = field(default=None, repr=False, compare=False)

    @property
    def still(self) -> bool:
        return abs(self.dx) < STILL and abs(self.dy) < STILL


@dataclass
class Pan:
    times: list[float] = field(default_factory=list)
    # position of each frame's picture, in scan pixels
    xs: list[float] = field(default_factory=list)
    ys: list[float] = field(default_factory=list)
    # its first and last frames, small and grey, to join it to the next
    first: np.ndarray | None = field(default=None, repr=False, compare=False)
    last: np.ndarray | None = field(default=None, repr=False, compare=False)

    @property
    def start(self) -> float:
        return self.times[0]

    @property
    def end(self) -> float:
        return self.times[-1]


def parse_time(text: str) -> float:
    parts = [float(p) for p in text.split(":")]
    seconds = 0.0
    for part in parts:
        seconds = seconds * 60 + part
    return seconds


def format_time(seconds: float) -> str:
    ms = round(seconds * 1000)
    h, ms = divmod(ms, 3_600_000)
    m, ms = divmod(ms, 60_000)
    s, ms = divmod(ms, 1000)
    return f"{h:02}:{m:02}:{s:02}.{ms:03}"


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("video", type=Path)
    parser.add_argument(
        "-o",
        "--output",
        type=Path,
        default=Path("."),
        help="folder for the panoramas (default: here)",
    )
    parser.add_argument("--start", type=parse_time, help="scan from here")
    parser.add_argument("--end", type=parse_time, help="scan up to here")
    parser.add_argument(
        "--min-extent",
        type=float,
        default=0.25,
        help="how far, in frames, a pan must go (default: 0.25)",
    )
    parser.add_argument(
        "--overlap",
        type=float,
        default=0.5,
        help="how much of a frame the frames used share (default: 0.5)",
    )
    parser.add_argument(
        "--blend",
        choices=["auto", "seams", "hugin", "plate", "nearest", "median"],
        default="auto",
        help="auto picks for each pan (default): a background plate where"
        " layers slide apart, hugin where nothing moves, else seams cut"
        " around what moves. Or one alone: seams; stitch-pano; plate; a"
        " plain cross-fade; or the median of many frames",
    )
    parser.add_argument(
        "--suffix",
        default="",
        help="added to each panorama's name, after -pano, to keep the"
        " results of several --blend side by side",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="write panoramas that look wrong too",
    )
    parser.add_argument(
        "--frames",
        action="store_true",
        help="also write the frames each panorama was made of",
    )
    parser.add_argument(
        "--list",
        action="store_true",
        help="only print the pans found",
    )
    return parser.parse_args()


def open_video(
    path: Path,
) -> tuple[av.container.InputContainer, av.VideoStream]:
    container = av.open(str(path))
    stream = container.streams.video[0]
    stream.thread_type = "AUTO"
    return container, stream


def decoded(
    path: Path, start: float | None, end: float | None
) -> Iterator[tuple[float, av.VideoFrame]]:
    """Yield (time, frame) for every frame from START to END, still
    undecoded to pixels, so each can be converted only as needed."""
    container, stream = open_video(path)
    with container:
        if start:
            assert stream.time_base
            container.seek(int(start / stream.time_base), stream=stream)
        for frame in container.decode(stream):
            time = frame.time
            if time is None:
                continue
            if start is not None and time < start - 1e-3:
                continue
            if end is not None and time > end + 1e-3:
                break
            yield time, frame


def frames(
    path: Path,
    start: float | None,
    end: float | None,
    fmt: str,
    width: int | None = None,
    height: int | None = None,
) -> Iterator[tuple[float, np.ndarray]]:
    """Yield (time, picture) for every frame from START to END."""
    for time, frame in decoded(path, start, end):
        yield (
            time,
            frame.to_ndarray(format=fmt, width=width, height=height),
        )


def detect_crop(path: Path, size: tuple[int, int]) -> Crop:
    """Find the picture inside the black bars, from frames across VIDEO."""
    container, stream = open_video(path)
    w, h = size
    brightest = np.zeros((h, w), np.uint8)
    with container:
        duration = float(container.duration or 0) / av.time_base
        assert stream.time_base
        for i in range(1, 25):
            container.seek(
                int(duration * i / 25 / stream.time_base), stream=stream
            )
            frame = next(container.decode(stream))
            img = frame.to_ndarray(format="gray", width=w, height=h)
            np.maximum(brightest, img, out=brightest)
    cols = np.flatnonzero(brightest.max(axis=0) > 40)
    rows = np.flatnonzero(brightest.max(axis=1) > 40)
    if not len(cols) or not len(rows):
        return Crop(0, 0, w, h)
    # a pixel more off each side, for the soft edge of the bars
    x0, x1 = cols[0] + 1, cols[-1]
    y0, y1 = rows[0] + 1, rows[-1]
    return Crop(int(x0), int(y0), int(x1 - x0), int(y1 - y0))


def shared(
    a: np.ndarray, b: np.ndarray, dx: int, dy: int
) -> tuple[np.ndarray, np.ndarray]:
    """The parts of A and B that show the same place, A's pixel (x, y)
    being B's (x - dx, y - dy)."""
    h, w = a.shape[:2]
    ax0, ax1 = max(0, dx), min(w, w + dx)
    ay0, ay1 = max(0, dy), min(h, h + dy)
    return (
        a[ay0:ay1, ax0:ax1],
        b[ay0 - dy : ay1 - dy, ax0 - dx : ax1 - dx],
    )


def measure(
    prev: np.ndarray, cur: np.ndarray, window: np.ndarray
) -> tuple[float, float, bool]:
    """How far the picture in CUR moved from PREV, and if that holds."""
    # a fade to black, or a flat colour, shows no motion to measure
    if prev.std() < MIN_CONTRAST or cur.std() < MIN_CONTRAST:
        return 0.0, 0.0, False
    (dx, dy), _ = cv2.phaseCorrelate(prev, cur, window)
    if holds(prev, cur, dx, dy):
        return dx, dy, True
    # a fast pan weakens the true peak under the window: try the next
    for px, py, _ in peaks(prev, cur, window)[1:]:
        if holds(prev, cur, px, py):
            return float(px), float(py), True
    return dx, dy, False


def holds(prev: np.ndarray, cur: np.ndarray, dx: float, dy: float) -> bool:
    """Whether CUR is PREV with its picture moved by (dx, dy)."""
    # what was at (x, y) in PREV is at (x + dx, y + dy) in CUR; the
    # camera, and the frame's place in the panorama, went the other way
    h, w = prev.shape
    ix, iy = round(dx), round(dy)
    if max(0, w - abs(ix)) * max(0, h - abs(iy)) < MIN_SHARED * w * h:
        return False
    a, b = shared(cur, prev, ix, iy)
    return float(np.median(np.abs(a - b))) < MAX_DIFF


def scan(
    path: Path, start: float | None, end: float | None, crop: Crop
) -> Iterator[Step]:
    window = cv2.createHanningWindow((crop.w, crop.h), cv2.CV_32F)
    prev: np.ndarray | None = None
    _, stream = open_video(path)
    w = SCAN_WIDTH
    h = round(w * stream.height / stream.width)
    del stream
    for time, img in frames(path, start, end, "gray", w, h):
        cur = crop.apply(img).astype(np.float32)
        if prev is None:
            yield Step(time, 0, 0, False, cur)
        else:
            dx, dy, ok = measure(prev, cur, window)
            yield Step(time, dx, dy, ok, cur)
        prev = cur


def runs(steps: Iterator[Step]) -> Iterator[Pan]:
    """Runs of frames that keep moving, however short or far."""

    def close(pan: Pan) -> Pan | None:
        # drop the still frames the run ended on
        while len(pan.times) > 2 and (
            abs(pan.xs[-1] - pan.xs[-2]) < STILL
            and abs(pan.ys[-1] - pan.ys[-2]) < STILL
        ):
            for lst in (pan.times, pan.xs, pan.ys):
                lst.pop()
        return pan if len(pan.times) >= 2 else None

    pan: Pan | None = None
    hold = 0
    last_time = 0.0
    last_img: np.ndarray | None = None
    for step in steps:
        moving = step.ok and not step.still
        if pan is not None:
            if moving or (step.ok and hold < MAX_HOLD):
                hold = 0 if moving else hold + 1
                # the camera goes against the picture
                pan.times.append(step.time)
                pan.xs.append(pan.xs[-1] - step.dx)
                pan.ys.append(pan.ys[-1] - step.dy)
                pan.last = step.img
                last_time, last_img = step.time, step.img
                continue
            if found := close(pan):
                yield found
            pan = None
        if moving:
            pan = Pan(
                [last_time, step.time],
                [0.0, -step.dx],
                [0.0, -step.dy],
                first=last_img,
                last=step.img,
            )
            hold = 0
        last_time, last_img = step.time, step.img
    if pan is not None and (found := close(pan)):
        yield found


def join(found: Iterator[Pan]) -> Iterator[Pan]:
    """Runs put back together where something cut into a pan: a flash,
    a cutaway, a hold too long; the picture after the break carries on
    from where it was before, within JOIN_GAP seconds."""
    pending: Pan | None = None
    window: np.ndarray | None = None
    for pan in found:
        if (
            pending is not None
            and pending.last is not None
            and pan.first is not None
            and pan.start - pending.end <= JOIN_GAP
        ):
            if window is None:
                h, w = pan.first.shape
                window = cv2.createHanningWindow((w, h), cv2.CV_32F)
            dx, dy, ok = measure(pending.last, pan.first, window)
            if ok:
                # the run's first frame, placed after the last before
                ox, oy = pending.xs[-1] - dx, pending.ys[-1] - dy
                pending.times += pan.times
                pending.xs += [ox + x for x in pan.xs]
                pending.ys += [oy + y for y in pan.ys]
                pending.last = pan.last
                continue
        if pending is not None:
            yield pending
        pending = pan
    if pending is not None:
        yield pending


def find_pans(
    steps: Iterator[Step], crop: Crop, min_extent: float
) -> Iterator[Pan]:
    """Runs, joined where something cut into them, that go far enough
    (MIN_EXTENT of the frame) and mostly one way."""
    for pan in join(runs(steps)):
        ex = (max(pan.xs) - min(pan.xs)) / crop.w
        ey = (max(pan.ys) - min(pan.ys)) / crop.h
        if max(ex, ey) < min_extent:
            continue
        path = sum(
            np.hypot(x1 - x0, y1 - y0)
            for x0, x1, y0, y1 in zip(
                pan.xs, pan.xs[1:], pan.ys, pan.ys[1:], strict=False
            )
        )
        net = np.hypot(pan.xs[-1] - pan.xs[0], pan.ys[-1] - pan.ys[0])
        if net < MIN_STRAIGHTNESS * path:
            continue
        yield pan


def pick(pan: Pan, crop: Crop, overlap: float) -> list[int]:
    """Frames of PAN about OVERLAP of a frame apart, first and last too;
    on a diagonal pan every frame, so its edges step as finely as the
    camera moved."""
    if diagonal(pan.xs, pan.ys, crop.w, crop.h):
        # but no more than DIAGONAL_FRAMES, held in memory at full size
        stride = -(-len(pan.times) // DIAGONAL_FRAMES)
        every = list(range(0, len(pan.times), stride))
        if every[-1] != len(pan.times) - 1:
            every.append(len(pan.times) - 1)
        return every
    chosen = [0]
    gap = 1 - overlap
    for i in range(1, len(pan.times)):
        far_x = abs(pan.xs[i] - pan.xs[chosen[-1]]) / crop.w
        far_y = abs(pan.ys[i] - pan.ys[chosen[-1]]) / crop.h
        if max(far_x, far_y) >= gap:
            # the frame before still shared enough; past the first,
            # this one is the furthest that does
            if i - 1 > chosen[-1]:
                chosen.append(i - 1)
            else:
                chosen.append(i)
    if chosen[-1] != len(pan.times) - 1:
        chosen.append(len(pan.times) - 1)
    return chosen


def refine(a: np.ndarray, b: np.ndarray, dx: int, dy: int) -> tuple[int, int]:
    """Correct the offset of B's picture from A's, found at scan size."""
    ga = cv2.cvtColor(a, cv2.COLOR_RGB2GRAY).astype(np.float32)
    gb = cv2.cvtColor(b, cv2.COLOR_RGB2GRAY).astype(np.float32)
    # B's picture sits at (dx, dy) from A's: B's pixel (x, y) is A's
    # (x + dx, y + dy)
    sa, sb = shared(ga, gb, dx, dy)
    if min(sa.shape) < 16:
        return dx, dy
    window = cv2.createHanningWindow((sa.shape[1], sa.shape[0]), cv2.CV_32F)
    (rx, ry), response = cv2.phaseCorrelate(sa, sb, window)
    if response < 0.05 or abs(rx) > 16 or abs(ry) > 16:
        return dx, dy
    return dx - round(rx), dy - round(ry)


def largest_rect(mask: np.ndarray) -> tuple[int, int, int, int]:
    """The largest rectangle of MASK that is all set, as x, y, w, h."""
    best = (0, 0, 0, 0)
    heights = np.zeros(mask.shape[1], int)
    for y, row in enumerate(mask):
        heights = np.where(row, heights + 1, 0)
        stack: list[int] = []
        for x in range(len(heights) + 1):
            hx = heights[x] if x < len(heights) else 0
            while stack and heights[stack[-1]] >= hx:
                top = heights[stack.pop()]
                left = stack[-1] + 1 if stack else 0
                if top * (x - left) > best[2] * best[3]:
                    best = (left, y - top + 1, x - left, int(top))
            stack.append(x)
    return best


def diagonal(
    xs: Sequence[float], ys: Sequence[float], w: float, h: float
) -> bool:
    """Whether frames of size (W, H) at (XS, YS) go at least DIAGONAL as
    far across as along."""
    ex = (max(xs) - min(xs)) / w
    ey = (max(ys) - min(ys)) / h
    return min(ex, ey) >= DIAGONAL * max(ex, ey)


def cut(canvas: np.ndarray, covered: np.ndarray, corners: bool) -> np.ndarray:
    """CANVAS cut to the largest rectangle COVERED all over, in blocks of
    8 pixels; with CORNERS, as on a diagonal pan, to all it spans, the
    corners left black, if the rectangle would lose more than
    1 - KEEP_CORNERS of it either way."""
    rows, cols = np.nonzero(covered)
    if not len(rows):
        return canvas[:0, :0]
    top, bottom = int(rows.min()), int(rows.max()) + 1
    left, right = int(cols.min()), int(cols.max()) + 1
    ch, cw = covered.shape
    padded = np.zeros((-(-ch // 8) * 8, -(-cw // 8) * 8), bool)
    padded[:ch, :cw] = covered
    blocks = padded.reshape(padded.shape[0] // 8, 8, -1, 8).all(axis=(1, 3))
    rx, ry, rw, rh = largest_rect(blocks)
    if corners and (
        rw * 8 < KEEP_CORNERS * (right - left)
        or rh * 8 < KEEP_CORNERS * (bottom - top)
    ):
        return canvas[top:bottom, left:right]
    return canvas[ry * 8 : (ry + rh) * 8, rx * 8 : (rx + rw) * 8]


def compose(
    images: list[np.ndarray], xs: list[int], ys: list[int], blend: str
) -> np.ndarray:
    return composed(images, xs, ys, blend)[0]


def composed(
    images: list[np.ndarray], xs: list[int], ys: list[int], blend: str
) -> tuple[np.ndarray, float]:
    """IMAGES laid at (XS, YS) by BLEND, cut to what they cover; and, for
    seams, how much of the seams the frames disagree on."""
    h, w = images[0].shape[:2]
    mismatch = 0.0
    x0, y0 = min(xs), min(ys)
    xs = [x - x0 for x in xs]
    ys = [y - y0 for y in ys]
    cw, ch = max(xs) + w, max(ys) + h

    covered = np.zeros((ch, cw), bool)
    for x, y in zip(xs, ys, strict=True):
        covered[y : y + h, x : x + w] = True

    if blend == "seams":
        canvas, mismatch = seamed(images, xs, ys, (cw, ch))
    elif blend == "median":
        stack = np.full((len(images), ch, cw, 3), np.nan, np.float32)
        for i, (img, x, y) in enumerate(zip(images, xs, ys, strict=True)):
            stack[i, y : y + h, x : x + w] = img
        out = nan_median(stack, (~np.isnan(stack[..., 0])).sum(axis=0))
        # the corners no frame showed are cut off below
        canvas = np.nan_to_num(out).astype(np.uint8)
    else:
        # each frame weighs most at its middle and fades out along the
        # pan, so neighbours cross-fade where they meet: a background
        # that slides apart from what the frames line up on softens
        # there, without a hard seam
        total = np.zeros((ch, cw, 3), np.float32)
        weight = np.zeros((ch, cw), np.float32)
        gy, gx = np.mgrid[0:h, 0:w].astype(np.float32)
        if (max(xs) - min(xs)) / w >= (max(ys) - min(ys)) / h:
            ramp = 1 - np.abs(gx - w / 2) / (w / 2) + 0 * gy
        else:
            ramp = 1 - np.abs(gy - h / 2) / (h / 2) + 0 * gx
        ramp = np.maximum(ramp, 1e-3) ** FADE_POWER
        for img, x, y in zip(images, xs, ys, strict=True):
            total[y : y + h, x : x + w] += img * ramp[..., None]
            weight[y : y + h, x : x + w] += ramp
        blended = total / np.maximum(weight, 1e-6)[..., None]
        canvas = np.rint(blended).clip(0, 255).astype(np.uint8)

    return cut(canvas, covered, diagonal(xs, ys, w, h)), mismatch


Piece = tuple[np.ndarray, tuple[int, int], np.ndarray]


def seamed(
    images: list[np.ndarray],
    xs: list[int],
    ys: list[int],
    size: tuple[int, int],
) -> tuple[np.ndarray, float]:
    """IMAGES at (XS, YS) on a canvas of SIZE (w, h), each pixel from one
    of them, with seams between them where a graph cut finds they agree,
    around what moves; and how much of the seams they still disagree on."""
    if len(images) > DENSE:
        # the cut, which goes around what moves, runs between DENSE of
        # them; the rest only fill the edges those leave, each pixel
        # from the frame whose middle is nearest
        stride = math.ceil(len(images) / DENSE)
        some = sorted({*range(0, len(images), stride), len(images) - 1})
        pieces = cut_pieces(
            [images[i] for i in some],
            [xs[i] for i in some],
            [ys[i] for i in some],
        )
        h, w = images[0].shape[:2]
        cut = np.zeros(size[::-1], bool)
        for i in some:
            cut[ys[i] : ys[i] + h, xs[i] : xs[i] + w] = True
        for img, (x, y), mask in nearest_pieces(images, xs, ys, size):
            ph, pw = mask.shape
            mask = mask & ~cut[y : y + ph, x : x + pw] * np.uint8(255)
            if mask.any():
                pieces.append((img, (x, y), mask))
    else:
        pieces = cut_pieces(images, xs, ys)
    # each pixel from one frame, the first whose mask holds it, so that
    # nothing that moved between frames shows through another; only
    # across the seam itself, FEATHER pixels wide, do they fade
    total = np.zeros((size[1], size[0], 3), np.float32)
    weight = np.zeros((size[1], size[0]), np.float32)
    filled = np.zeros((size[1], size[0]), bool)
    hard = np.zeros((size[1], size[0], 3), np.uint8)
    edge, bad = 0, 0
    for img, (x, y), mask in pieces:
        h, w = mask.shape
        before = filled[y : y + h, x : x + w].copy()
        take = (mask > 0) & ~before
        # how well this frame meets those laid before it, just along
        # the seam: where it does not, as on a layer that slides past
        # another, no cut can hide it
        ring = (
            (cv2.dilate(take.astype(np.uint8), SEAM_RING) > 0)
            & before
            & (mask > 0)
            & ~take
        )
        if ring.any():
            diff = cv2.absdiff(img, hard[y : y + h, x : x + w]).max(axis=-1)
            edge += int(ring.sum())
            bad += int((diff[ring] > SEAM_DIFF).sum())
        hard[y : y + h, x : x + w][take] = img[take]
        filled[y : y + h, x : x + w] |= take
        soft = cv2.GaussianBlur(take.astype(np.float32), (0, 0), FEATHER)
        # no further than the frame shows, nor past its own mask's grow
        soft *= mask > 0
        total[y : y + h, x : x + w] += img * soft[..., None]
        weight[y : y + h, x : x + w] += soft
    canvas = total / np.maximum(weight, 1e-6)[..., None]
    out = np.rint(canvas).clip(0, 255).astype(np.uint8)
    return out, bad / edge if edge else 0.0


def cut_pieces(
    images: list[np.ndarray], xs: list[int], ys: list[int]
) -> list[Piece]:
    """Each of IMAGES whole, with where a graph cut, found at
    SEAM_SCALE, keeps it."""
    small = [
        cv2.resize(img, (0, 0), fx=SEAM_SCALE, fy=SEAM_SCALE).astype(
            np.float32
        )
        for img in images
    ]
    corners = [
        (round(x * SEAM_SCALE), round(y * SEAM_SCALE))
        for x, y in zip(xs, ys, strict=True)
    ]
    masks = [np.full(img.shape[:2], 255, np.uint8) for img in small]
    finder = cv2.detail.GraphCutSeamFinder("COST_COLOR_GRAD")
    masks = finder.find(
        [cv2.UMat(img) for img in small],
        corners,
        [cv2.UMat(mask) for mask in masks],
    )
    pieces = []
    for img, x, y, mask in zip(images, xs, ys, masks, strict=True):
        mask = mask.get() if isinstance(mask, cv2.UMat) else mask
        h, w = img.shape[:2]
        full = cv2.resize(mask, (w, h), interpolation=cv2.INTER_NEAREST)
        pieces.append((img, (x, y), cv2.dilate(full, GROW)))
    return pieces


def nearest_pieces(
    images: list[np.ndarray],
    xs: list[int],
    ys: list[int],
    size: tuple[int, int],
) -> list[Piece]:
    """Each of IMAGES where its middle is the nearest, found at
    SEAM_SCALE, cut down to that."""
    h, w = images[0].shape[:2]
    sw, sh = math.ceil(size[0] * SEAM_SCALE), math.ceil(size[1] * SEAM_SCALE)
    gy, gx = np.mgrid[0:sh, 0:sw].astype(np.float32)
    best = np.full((sh, sw), np.inf, np.float32)
    owner = np.full((sh, sw), -1, np.int32)
    for i, (x, y) in enumerate(zip(xs, ys, strict=True)):
        x0, y0 = int(x * SEAM_SCALE), int(y * SEAM_SCALE)
        x1 = min(sw, math.ceil((x + w) * SEAM_SCALE))
        y1 = min(sh, math.ceil((y + h) * SEAM_SCALE))
        cx, cy = (x + w / 2) * SEAM_SCALE, (y + h / 2) * SEAM_SCALE
        dist = np.maximum(
            np.abs(gx[y0:y1, x0:x1] - cx) / (w * SEAM_SCALE),
            np.abs(gy[y0:y1, x0:x1] - cy) / (h * SEAM_SCALE),
        )
        nearer = dist < best[y0:y1, x0:x1]
        best[y0:y1, x0:x1][nearer] = dist[nearer]
        owner[y0:y1, x0:x1][nearer] = i
    owner = cv2.resize(owner, size, interpolation=cv2.INTER_NEAREST)
    pieces = []
    for i, (img, x, y) in enumerate(zip(images, xs, ys, strict=True)):
        mine = (owner[y : y + h, x : x + w] == i).astype(np.uint8) * 255
        if not mine.any():
            continue
        mine = cv2.dilate(mine, GROW)
        rows, cols = np.nonzero(mine)
        top, bottom = rows.min(), rows.max() + 1
        left, right = cols.min(), cols.max() + 1
        pieces.append(
            (
                img[top:bottom, left:right],
                (x + int(left), y + int(top)),
                mine[top:bottom, left:right],
            )
        )
    return pieces


def disagreement(a: np.ndarray, b: np.ndarray, dx: int, dy: int) -> float:
    """How much of what A and B share differs: something moving in the
    frame, or a dissolve. B's picture sits at (dx, dy) from A's."""
    ga = cv2.GaussianBlur(cv2.cvtColor(a, cv2.COLOR_RGB2GRAY), (9, 9), 0)
    gb = cv2.GaussianBlur(cv2.cvtColor(b, cv2.COLOR_RGB2GRAY), (9, 9), 0)
    sa, sb = shared(ga, gb, dx, dy)
    if not sa.size:
        return 1.0
    diff = cv2.absdiff(sa, sb)
    return float(np.mean(diff > 30))


def blurred(img: np.ndarray, horizontal: bool) -> bool:
    """Whether IMG is smeared along the pan, as in a whip pan."""
    grey = cv2.cvtColor(img, cv2.COLOR_RGB2GRAY).astype(np.float32)
    gx = float(np.mean(np.abs(cv2.Sobel(grey, cv2.CV_32F, 1, 0))))
    gy = float(np.mean(np.abs(cv2.Sobel(grey, cv2.CV_32F, 0, 1))))
    along, across = (gx, gy) if horizontal else (gy, gx)
    return along < BLUR_RATIO * across


def peaks(
    a: np.ndarray, b: np.ndarray, window: np.ndarray, count: int = 5
) -> list[tuple[int, int, float]]:
    """The strongest shifts from A to B, as (dx, dy, strength): one for
    each layer that moves its own way, as cv2.phaseCorrelate finds one."""
    # OpenCV's float32 transforms: several times numpy's complex128 ones
    win = window.astype(np.float32)
    fa = cv2.dft(a.astype(np.float32) * win, flags=cv2.DFT_COMPLEX_OUTPUT)
    fb = cv2.dft(b.astype(np.float32) * win, flags=cv2.DFT_COMPLEX_OUTPUT)
    cross = cv2.mulSpectrums(fb, fa, 0, conjB=True)
    magnitude = cv2.magnitude(cross[..., 0], cross[..., 1]) + 1e-9
    cross = cross / magnitude[..., None]
    surface = cv2.idft(cross, flags=cv2.DFT_REAL_OUTPUT | cv2.DFT_SCALE)
    surface = cv2.GaussianBlur(np.fft.fftshift(surface), (3, 3), 0)
    cy, cx = surface.shape[0] // 2, surface.shape[1] // 2
    found = []
    for _ in range(count):
        y, x = np.unravel_index(int(np.argmax(surface)), surface.shape)
        found.append((int(x) - cx, int(y) - cy, float(surface[y, x])))
        surface[max(0, y - 3) : y + 4, max(0, x - 3) : x + 4] = -1
    return found


def parallax(
    greys: list[np.ndarray], speed: float = 0.0
) -> list[tuple[float, float]]:
    """The speeds, in scan pixels a frame, of layers that move apart
    through the pan, as cels over a background or the planes of a
    multiplane shot; none when the picture moves as one, or too fast
    (SPEED, a share of the frame a frame) to tell."""
    gap = LAYER_GAP
    if speed > 0:
        # frames far enough apart to measure, close enough to overlap
        gap = min(LAYER_GAP, int(LAYER_REACH / speed))
        if gap < 2:
            return []
    samples = range(0, len(greys) - gap, 2)
    if len(samples) < 4:
        return []
    h, w = greys[0].shape
    window = cv2.createHanningWindow((w, h), cv2.CV_64F)
    # (vx, vy, weight) of each layer, and the samples it shows in
    layers: list[list[float]] = []
    seen: list[set[int]] = []
    for k, i in enumerate(samples):
        found = peaks(greys[i], greys[i + gap], window)
        top = found[0][2]
        for dx, dy, strength in found:
            if strength < 0.3 * top:
                continue
            vx, vy = dx / gap, dy / gap
            for layer, where in zip(layers, seen, strict=True):
                # a pan that speeds up is still one layer
                apart = max(
                    LAYER_APART,
                    LAYER_APART_SHARE * np.hypot(layer[0], layer[1]),
                )
                if abs(layer[0] - vx) <= apart and abs(layer[1] - vy) <= apart:
                    total = layer[2] + strength
                    layer[0] = (layer[0] * layer[2] + vx * strength) / total
                    layer[1] = (layer[1] * layer[2] + vy * strength) / total
                    layer[2] = total
                    where.add(k)
                    break
            else:
                layers.append([vx, vy, strength])
                seen.append({k})
    order = sorted(range(len(layers)), key=lambda k: -layers[k][2])
    layers = [layers[k] for k in order]
    seen = [seen[k] for k in order]
    strongest = layers[0][2]
    for a in range(len(layers)):
        for b in range(a + 1, len(layers)):
            weaker = min(layers[a][2], layers[b][2])
            together = len(seen[a] & seen[b])
            if (
                weaker >= LAYER_WEIGHT * strongest
                and together >= LAYER_SHARE * len(samples)
            ):
                return [
                    (layers[a][0], layers[a][1]),
                    (layers[b][0], layers[b][1]),
                ]
    return []


def follow(
    greys: list[np.ndarray], keys: list[int], speed: tuple[float, float]
) -> dict[int, tuple[float, float]]:
    """Where the layer moving at SPEED puts each frame of KEYS, in scan
    pixels: for each frame, the shift from the frame before nearest to
    what that speed makes of the frames between."""
    h, w = greys[0].shape
    window = cv2.createHanningWindow((w, h), cv2.CV_64F)
    vx, vy = speed
    pos = {keys[0]: (0.0, 0.0)}
    for prev, cur in zip(keys, keys[1:], strict=False):
        gap = cur - prev
        ex, ey = vx * gap, vy * gap
        # slack for a layer shot on twos or threes
        slack = max(2.0, 0.3 * np.hypot(ex, ey)) + 2 * np.hypot(vx, vy)
        near = [
            (np.hypot(dx - ex, dy - ey), dx, dy)
            for dx, dy, _ in peaks(greys[prev], greys[cur], window, 8)
            if np.hypot(dx - ex, dy - ey) <= slack
        ]
        dx, dy = (min(near)[1], min(near)[2]) if near else (ex, ey)
        # the frame goes against its picture
        pos[cur] = (pos[prev][0] - dx, pos[prev][1] - dy)
    return pos


def refine_near(
    a: np.ndarray, b: np.ndarray, dx: int, dy: int, reach: int = 12
) -> tuple[int, int]:
    """As refine, but taking the correction nearest none, so the layer
    already followed stays the one lined up."""
    ga = cv2.cvtColor(a, cv2.COLOR_RGB2GRAY).astype(np.float64)
    gb = cv2.cvtColor(b, cv2.COLOR_RGB2GRAY).astype(np.float64)
    sa, sb = shared(ga, gb, dx, dy)
    if min(sa.shape) < 32:
        return dx, dy
    window = cv2.createHanningWindow((sa.shape[1], sa.shape[0]), cv2.CV_64F)
    near = [
        (np.hypot(rx, ry), rx, ry)
        for rx, ry, _ in peaks(sa, sb, window, 8)
        if abs(rx) <= reach and abs(ry) <= reach
    ]
    if not near:
        return dx, dy
    _, rx, ry = min(near)
    return dx - rx, dy - ry


def nan_median(stack: np.ndarray, count: np.ndarray) -> np.ndarray:
    """The median along the first axis of STACK, NaN left out, COUNT
    being how many are not NaN at each place: np.nanmedian's answer, but
    by sorting, which puts the NaN last, many times faster."""
    ordered = np.sort(stack, axis=0)
    low = np.clip((count - 1) // 2, 0, None)[None, ..., None]
    high = np.clip(count // 2, 0, None)[None, ..., None]
    a = np.take_along_axis(ordered, low, axis=0)[0]
    b = np.take_along_axis(ordered, high, axis=0)[0]
    median = (a + b) / 2
    median[count == 0] = np.nan
    return median


def plate(
    images: list[np.ndarray], xs: list[int], ys: list[int]
) -> tuple[np.ndarray, float]:
    """The median of IMAGES laid at XS, YS, cut to where at least three
    frames show, and how much of it the frames do not agree on: what
    cels moving across the background left behind."""
    h, w = images[0].shape[:2]
    x0, y0 = min(xs), min(ys)
    xs = [x - x0 for x in xs]
    ys = [y - y0 for y in ys]
    cw, ch = max(xs) + w, max(ys) + h
    canvas = np.zeros((ch, cw, 3), np.uint8)
    count = np.zeros((ch, cw), np.int32)
    agree = np.zeros((ch, cw), np.float32)
    # a band of rows at a time, to keep the stack small
    band = 64
    for top in range(0, ch, band):
        bottom = min(ch, top + band)
        stack = np.full((len(images), bottom - top, cw, 3), np.nan, np.float32)
        for k, (img, x, y) in enumerate(zip(images, xs, ys, strict=True)):
            lo, hi = max(top, y), min(bottom, y + h)
            if lo < hi:
                stack[k, lo - top : hi - top, x : x + w] = img[lo - y : hi - y]
        shown = ~np.isnan(stack[..., 0])
        median = nan_median(stack, shown.sum(axis=0))
        close = np.abs(stack - median).max(axis=3) <= PLATE_AGREE
        count[top:bottom] = shown.sum(axis=0)
        agree[top:bottom] = (close & shown).sum(axis=0) / np.maximum(
            count[top:bottom], 1
        )
        canvas[top:bottom] = np.nan_to_num(median).astype(np.uint8)
    # where fewer than three frames meet, the median is no median
    enough = count >= 3
    canvas[~enough] = 0
    shown = enough & (agree < 0.5)
    covered = float(shown.sum() / max(1, enough.sum()))
    return cut(canvas, enough, diagonal(xs, ys, w, h)), covered


@dataclass
class Result:
    pano: np.ndarray | None
    # how much of what the frames share differs, at worst
    different: float
    reason: str
    used: list[tuple[float, np.ndarray]]
    note: str = ""
    # a background plate the cels still smudge, kept apart from the rest
    smudged: bool = False


def stitch(
    video: Path,
    pan: Pan,
    chosen: list[int],
    crop: Crop,
    scale: tuple[float, float],
    scan: tuple[int, int],
    blend: str,
    min_extent: float,
    force: bool,
) -> Result:
    full = crop.scaled(*scale)
    n = len(pan.times)
    # enough frames for a median, few enough to stack in memory
    sampled = {
        round(i * (n - 1) / (MEDIAN_FRAMES - 1)) for i in range(MEDIAN_FRAMES)
    }
    wanted = set(chosen) | sampled
    times = {round(pan.times[i], 3): i for i in wanted}
    got: dict[int, np.ndarray] = {}
    greys: list[np.ndarray] = []
    in_pan = {round(t, 3) for t in pan.times}
    for time, frame in decoded(video, pan.start, pan.end):
        # what cut into a joined pan is no part of it
        if round(time, 3) not in in_pan:
            continue
        # every frame small and grey, as the scan saw it, straight from
        # the decoder; only those used in full and in colour
        small = frame.to_ndarray(format="gray", width=scan[0], height=scan[1])
        greys.append(crop.apply(small).astype(np.float64))
        if (i := times.get(round(time, 3))) is not None:
            got[i] = full.apply(frame.to_ndarray(format="rgb24")).copy()
    order = sorted(got)
    pos: dict[int, tuple[int, int]] = {
        order[0]: (
            round(pan.xs[order[0]] * scale[0]),
            round(pan.ys[order[0]] * scale[1]),
        )
    }
    # line each frame up with the one before, at full size
    for prev, cur in zip(order, order[1:], strict=False):
        guess_x = round((pan.xs[cur] - pan.xs[prev]) * scale[0])
        guess_y = round((pan.ys[cur] - pan.ys[prev]) * scale[1])
        dx, dy = refine(got[prev], got[cur], guess_x, guess_y)
        pos[cur] = (pos[prev][0] + dx, pos[prev][1] + dy)
    used = [(pan.times[i], got[i]) for i in chosen]

    horizontal = direction(pan) in ("left", "right")
    worst = max(
        disagreement(
            got[a], got[b], pos[b][0] - pos[a][0], pos[b][1] - pos[a][1]
        )
        for a, b in zip(chosen, chosen[1:], strict=False)
    )
    h, w = full.h, full.w

    def too_small(img: np.ndarray) -> bool:
        return max(img.shape[1] / w, img.shape[0] / h) < 1 + min_extent

    reason = ""
    note = ""
    # how far, as a share of the frame, the pan goes in a frame
    speed = max(
        (max(pan.xs) - min(pan.xs)) / crop.w,
        (max(pan.ys) - min(pan.ys)) / crop.h,
    ) / max(1, n - 1)
    layers = parallax(greys, speed)
    if sum(blurred(img, horizontal) for _, img in used) * 2 > len(used):
        reason = "smeared by motion blur"
    elif blend == "plate" and not layers:
        return Result(None, worst, "no layers slide apart", used)
    elif layers and blend in ("seams", "hugin"):
        # stitched all the same, to be judged by eye
        speeds = " and ".join(
            f"{np.hypot(vx, vy) * scale[0]:.0f}" for vx, vy in layers
        )
        note = f"layers move apart ({speeds} px a frame)"
    elif layers:
        speeds = " and ".join(
            f"{np.hypot(vx, vy) * scale[0]:.0f}" for vx, vy in layers
        )
        reason = f"layers move apart ({speeds} px a frame)"
        if not force:
            # the background is the slowest layer that moves; one
            # that holds still is a cel
            moving = [v for v in layers if np.hypot(*v) >= STILL / 2]
            if not moving:
                return Result(None, worst, reason, used)
            speed = min(moving, key=lambda v: np.hypot(*v))
            keys = sorted(sampled)
            scan_pos = follow(greys, keys, speed)
            at = {
                keys[0]: (
                    round(scan_pos[keys[0]][0] * scale[0]),
                    round(scan_pos[keys[0]][1] * scale[1]),
                )
            }
            for prev, cur in zip(keys, keys[1:], strict=False):
                dx, dy = refine_near(
                    got[prev],
                    got[cur],
                    round((scan_pos[cur][0] - scan_pos[prev][0]) * scale[0]),
                    round((scan_pos[cur][1] - scan_pos[prev][1]) * scale[1]),
                )
                at[cur] = (at[prev][0] + dx, at[prev][1] + dy)
            pano, covered = plate(
                [got[i] for i in keys],
                [at[i][0] for i in keys],
                [at[i][1] for i in keys],
            )
            if too_small(pano):
                return Result(
                    None,
                    worst,
                    f"{reason}, and the background plate is too small",
                    used,
                )
            return Result(
                pano,
                worst,
                "",
                used,
                note=f"{reason}: a background plate, cels left out"
                + (
                    f", though they smudge {covered:.0%} of it"
                    if covered > MAX_COVERED
                    else ""
                ),
                smudged=covered > MAX_COVERED,
            )
    elif worst > MAX_DIFFERENT:
        reason = "the picture changes: a dissolve, or busy animation"
    elif worst > MAX_DIFFERENT_UNHELD and blend in ("auto", "seams"):
        # too much moves for any seam to go around it all
        reason = "the frames differ too much to stitch without ghosts"
    if reason and not force:
        return Result(None, worst, reason, used)

    images = [got[i] for i in chosen]
    spots = [pos[i] for i in chosen]
    if blend in ("auto", "seams", "hugin") and not force:
        if (grown := zoom(images)) > MAX_ZOOM:
            return Result(None, worst, f"the camera zooms ({grown:.0%})", used)

    pano: np.ndarray | None = None
    if blend == "auto" and worst <= HUGIN_BELOW:
        pano, failure = hugin_whole(images, spots, (w, h))
        if pano is None:
            reason = f"{failure}; seamed instead"
    elif blend == "hugin":
        pano, failure = hugin_whole(images, spots, (w, h))
        if pano is None and not force:
            return Result(None, worst, failure, used, note=note)
        if pano is None:
            if worst > MAX_DIFFERENT_UNHELD and not force:
                # nothing for hugin to hold on to, and too much moving
                # to lay the frames side by side without seams showing
                return Result(
                    None,
                    worst,
                    f"{failure}, and the frames differ too much to lay"
                    " side by side",
                    used,
                )
            reason = f"{failure}; seamed here instead"
            blend = "seams"
    if pano is None:
        keys = sorted(sampled & set(got)) if blend == "median" else chosen
        pano, mismatch = composed(
            [got[i] for i in keys],
            [pos[i][0] for i in keys],
            [pos[i][1] for i in keys],
            "seams" if blend == "auto" else blend,
        )
        if blend == "seams" and mismatch > SEAM_MISMATCH:
            note = ", ".join(
                filter(None, [note, f"seams meet badly ({mismatch:.0%})"])
            )
        if blend == "auto" and mismatch > SEAM_MISMATCH:
            # layers that slide apart meet badly at any seam: hugin may
            # warp them together
            warped, failure = hugin_whole(images, spots, (w, h))
            if warped is not None:
                pano = warped
                reason = (
                    f"seams met badly ({mismatch:.0%}), so {STITCH_PANO}"
                    " warped them"
                )
            elif not force:
                return Result(
                    None,
                    worst,
                    f"seams meet badly ({mismatch:.0%}), as where the"
                    f" camera follows a character, and {failure}",
                    used,
                )
    if too_small(pano) and not force:
        return Result(
            None, worst, "too little left once the corners are cut off", used
        )
    return Result(pano, worst, reason, used, note=note)


def zoom(images: list[np.ndarray]) -> float:
    """How much the picture grows or shrinks from the first of IMAGES to
    the last, at most along the way, from the scale of a similarity
    fitted to features matched between neighbours."""
    step = max(1, math.ceil(len(images) / ZOOM_FRAMES))
    some = images[::step] + ([images[-1]] if (len(images) - 1) % step else [])
    orb = cv2.ORB.create(1000)
    matcher = cv2.BFMatcher(cv2.NORM_HAMMING, crossCheck=True)
    found = []
    for img in some:
        grey = cv2.cvtColor(img, cv2.COLOR_RGB2GRAY)
        f = ZOOM_WIDTH / grey.shape[1]
        grey = cv2.resize(grey, (0, 0), fx=f, fy=f)
        found.append(orb.detectAndCompute(grey, None))
    total, worst = 0.0, 0.0
    for (ka, da), (kb, db) in zip(found, found[1:], strict=False):
        if da is None or db is None:
            continue
        matches = matcher.match(da, db)
        if len(matches) < ZOOM_MATCHES:
            continue
        a = np.array([ka[m.queryIdx].pt for m in matches], np.float32)
        b = np.array([kb[m.trainIdx].pt for m in matches], np.float32)
        fit, inliers = cv2.estimateAffinePartial2D(a, b)
        if fit is None or inliers.sum() < ZOOM_MATCHES:
            continue
        total += math.log(math.hypot(fit[0, 0], fit[1, 0]))
        worst = max(worst, abs(total))
    return math.exp(worst) - 1


def hugin_whole(
    images: list[np.ndarray],
    spots: list[tuple[int, int]],
    size: tuple[int, int],
) -> tuple[np.ndarray | None, str]:
    """IMAGES, found at SPOTS, stitched by hugin, unless it left some of
    them out: then None and why. Only frames HUGIN_GAP of a frame apart
    go in, as enblend refuses frames that others cover over."""
    w, h = size
    keep = [0]
    for i in range(1, len(spots)):
        far = max(
            abs(spots[i][0] - spots[keep[-1]][0]) / w,
            abs(spots[i][1] - spots[keep[-1]][1]) / h,
        )
        if far >= HUGIN_GAP:
            keep.append(i)
        elif i == len(spots) - 1:
            # the last frame, too close to the one before, takes its place
            if len(keep) > 1:
                keep[-1] = i
            else:
                keep.append(i)
    images = [images[i] for i in keep]
    spots = [spots[i] for i in keep]
    pano, failure = hugin(images)
    if pano is None:
        return None, failure
    # hugin leaves out frames it finds nothing to join by, as plain
    # dark cels, and stitches the rest without a word
    span_x = max(x for x, _ in spots) - min(x for x, _ in spots)
    span_y = max(y for _, y in spots) - min(y for _, y in spots)
    if span_x / w >= span_y / h:
        got_len, want_len = pano.shape[1], w + span_x
    else:
        got_len, want_len = pano.shape[0], h + span_y
    if got_len < HUGIN_SHARE * want_len:
        return None, f"{STITCH_PANO} left frames out"
    return pano, ""


def hugin(images: list[np.ndarray]) -> tuple[np.ndarray | None, str]:
    """Stitch IMAGES with stitch-pano: hugin's control points, rotation
    and shift, a warp to make them meet, and enblend's seams."""
    if not shutil.which(STITCH_PANO):
        return None, f"{STITCH_PANO} is not on PATH"
    with tempfile.TemporaryDirectory() as tmp:
        folder = Path(tmp)
        paths = []
        for k, img in enumerate(images):
            path = folder / f"{k:03}.png"
            cv2.imwrite(str(path), cv2.cvtColor(img, cv2.COLOR_RGB2BGR))
            paths.append(str(path))
        out = folder / "pano.png"
        result = subprocess.run(
            [STITCH_PANO, "-o", str(out), *paths],
            capture_output=True,
            text=True,
        )
        if result.returncode or not out.exists():
            return None, f"{STITCH_PANO} failed"
        pano = cv2.imread(str(out), cv2.IMREAD_COLOR)
        if pano is None:
            return None, f"{STITCH_PANO} wrote nothing readable"
        return cv2.cvtColor(pano, cv2.COLOR_BGR2RGB), ""


def write_jpeg(path: Path, rgb: np.ndarray) -> None:
    ok, data = cv2.imencode(
        ".jpg",
        cv2.cvtColor(rgb, cv2.COLOR_RGB2BGR),
        [cv2.IMWRITE_JPEG_QUALITY, 95],
    )
    if not ok:
        raise RuntimeError(f"cannot encode {path}")
    # a new file put in place of the old: overwriting one in place
    # fails now and then on a network mount such as sshfs
    part = path.with_name(f".{path.name}.part")
    for attempt in range(WRITE_TRIES):
        try:
            part.write_bytes(data.tobytes())
            part.replace(path)
            return
        except PermissionError:
            # sshfs turns writes away now and then, more so several at once
            if attempt == WRITE_TRIES - 1:
                raise
            sleep(1 + attempt)


def direction(pan: Pan) -> str:
    dx = pan.xs[-1] - pan.xs[0]
    dy = pan.ys[-1] - pan.ys[0]
    if abs(dx) >= abs(dy):
        return "right" if dx > 0 else "left"
    return "down" if dy > 0 else "up"


def main() -> None:
    args = parse_args()
    _, stream = open_video(args.video)
    sw = SCAN_WIDTH
    sh = round(sw * stream.height / stream.width)
    scale = (stream.width / sw, stream.height / sh)
    del stream

    crop = detect_crop(args.video, (sw, sh))
    pans = find_pans(
        scan(args.video, args.start, args.end, crop), crop, args.min_extent
    )
    if not args.list:
        args.output.mkdir(parents=True, exist_ok=True)
    name = re.sub(r"[/\\]", "_", args.video.name)
    found = written = 0
    for pan in pans:
        found += 1
        chosen = pick(pan, crop, args.overlap)
        extent = max(
            (max(pan.xs) - min(pan.xs)) / crop.w,
            (max(pan.ys) - min(pan.ys)) / crop.h,
        )
        line = (
            f"{format_time(pan.start)}-{format_time(pan.end)}"
            f" {direction(pan):5} {1 + extent:.2f} frames wide,"
            f" {len(pan.times)} frames"
        )
        if args.list:
            print(line, flush=True)
            continue
        result = stitch(
            args.video,
            pan,
            chosen,
            crop,
            scale,
            (sw, sh),
            args.blend,
            args.min_extent,
            args.force,
        )
        line += f", {result.different:.0%} differs"
        if result.pano is None:
            print(f"{line}: skipped, {result.reason}", flush=True)
            continue
        folder = args.output / "smudged" if result.smudged else args.output
        folder.mkdir(exist_ok=True)
        stem = f"shot-{name}-{format_time(pan.start)}-pano{args.suffix}"
        out = folder / f"{stem}.jpg"
        write_jpeg(out, result.pano)
        written += 1
        note = f", though {result.reason}" if result.reason else ""
        if result.note:
            note += f", {result.note}"
        print(
            f"{line}: {out.relative_to(args.output)}, {len(result.used)}"
            f" frames used{note}",
            flush=True,
        )
        if args.frames:
            for time, img in result.used:
                shot = args.output / f"shot-{name}-{format_time(time)}.jpg"
                write_jpeg(shot, img)
    if not found:
        print("no pans found", file=sys.stderr)
    elif not args.list:
        print(f"{written} of {found} pans written", file=sys.stderr)


if __name__ == "__main__":
    main()
