import cv2
import numpy as np
import pytest
from loader import load

pano = load("pano")

CROP = pano.Crop(0, 0, 100, 80)


def steps(*moves: tuple[float, float, bool]) -> list:
    return [
        pano.Step(i / 24, dx, dy, ok) for i, (dx, dy, ok) in enumerate(moves)
    ]


def texture(h: int, w: int, seed: int = 1, grain: int = 8) -> np.ndarray:
    rng = np.random.default_rng(seed)
    noise = rng.random((h // grain, w // grain)).astype(np.float32) * 255
    return cv2.resize(noise, (w, h), interpolation=cv2.INTER_CUBIC)


@pytest.mark.parametrize(
    ("text", "seconds"),
    [("0:05:13.688", 313.688), ("05:13", 313.0), ("42.5", 42.5)],
)
def test_parse_time(text: str, seconds: float) -> None:
    assert pano.parse_time(text) == pytest.approx(seconds)


def test_format_time_matches_the_screenshot_names() -> None:
    assert pano.format_time(4370.2041) == "01:12:50.204"
    assert pano.format_time(0) == "00:00:00.000"


def test_measure_finds_the_shift() -> None:
    world = texture(80, 200)
    prev = world[:, 40:140].copy()
    cur = world[:, 52:152].copy()
    window = cv2.createHanningWindow((100, 80), cv2.CV_32F)
    dx, dy, ok = pano.measure(prev, cur, window)
    # the camera went right, so the picture went left
    assert ok
    assert dx == pytest.approx(-12, abs=0.5)
    assert dy == pytest.approx(0, abs=0.5)


def test_measure_refuses_a_cut() -> None:
    prev = texture(80, 100)
    cur = np.flipud(prev).copy()
    window = cv2.createHanningWindow((100, 80), cv2.CV_32F)
    assert not pano.measure(prev, cur, window)[2]


def test_measure_refuses_a_black_frame() -> None:
    black = np.zeros((80, 100), np.float32)
    window = cv2.createHanningWindow((100, 80), cv2.CV_32F)
    assert not pano.measure(black, black, window)[2]


def test_a_pan_with_holds_is_one_pan() -> None:
    moves = [(0, 0, False)] + [(-10, 0, True), (0, 0, True)] * 4
    moves += [(0, 0, False)]
    (found,) = pano.find_pans(iter(steps(*moves)), CROP, 0.25)
    assert found.start == 0
    # the hold it ended on is not part of it
    assert found.xs[-1] == 40
    assert len(found.times) == 8


def test_a_fast_pan_of_two_steps_counts() -> None:
    moves = [(0, 0, False), (-40, 0, True), (-40, 0, True), (0, 0, False)]
    (found,) = pano.find_pans(iter(steps(*moves)), CROP, 0.25)
    assert found.xs == [0, 40, 80]


def test_too_short_and_shaking_are_not_pans() -> None:
    short = [(0, 0, False), (-5, 0, True), (-5, 0, True)]
    assert not list(pano.find_pans(iter(steps(*short)), CROP, 0.25))
    shake = [(0, 0, False)] + [(-30, 0, True), (30, 0, True)] * 3
    assert not list(pano.find_pans(iter(steps(*shake)), CROP, 0.25))


def test_pick_keeps_frames_about_half_a_frame_apart() -> None:
    pan = pano.Pan(
        times=[i / 24 for i in range(11)],
        xs=[i * 10.0 for i in range(11)],
        ys=[0.0] * 11,
    )
    assert pano.pick(pan, CROP, 0.5) == [0, 4, 8, 10]


def test_largest_rect() -> None:
    mask = np.zeros((6, 8), bool)
    mask[1:5, 0:6] = True
    mask[0:3, 5:8] = True
    assert pano.largest_rect(mask) == (0, 1, 6, 4)


def test_compose_lays_frames_side_by_side() -> None:
    world = np.dstack([texture(80, 260)] * 3).astype(np.uint8)
    images = [world[:, x : x + 100] for x in (0, 80, 160)]
    out = pano.compose(images, [0, 80, 160], [0, 0, 0], "nearest")
    assert out.shape == (80, 256, 3)
    assert np.array_equal(out, world[:, :256])


def test_disagreement() -> None:
    world = np.dstack([texture(80, 200)] * 3).astype(np.uint8)
    a, b = world[:, :100], world[:, 50:150].copy()
    assert pano.disagreement(a, b, 50, 0) == 0
    b[:, :50] = 255 - b[:, :50]
    assert pano.disagreement(a, b, 50, 0) > 0.5


def layered(steps: int, fg_speed: float | None) -> list[np.ndarray]:
    """A background that slides 3 pixels a frame, with a block of cel
    over it at FG_SPEED, or none."""
    world = texture(80, 400, grain=2)
    cel = texture(40, 48, seed=2, grain=2)
    greys = []
    for t in range(steps):
        frame = world[:, 3 * t : 3 * t + 100].astype(np.float64)
        if fg_speed is not None:
            x = 20 + round(fg_speed * t)
            frame[20:60, x : x + 48] = cel
        greys.append(frame)
    return greys


def test_parallax_finds_a_cel_over_a_moving_background() -> None:
    layers = pano.parallax(layered(30, 0))
    assert len(layers) == 2
    speeds = sorted(abs(vx) for vx, _ in layers)
    assert speeds == pytest.approx([0, 3], abs=0.5)


def test_parallax_leaves_a_plain_pan_alone() -> None:
    assert pano.parallax(layered(30, None)) == []


def test_parallax_leaves_a_pan_that_turns_alone() -> None:
    world = texture(300, 400)
    greys = [world[0:80, 3 * t : 3 * t + 100] for t in range(16)]
    greys += [world[3 * t : 3 * t + 80, 45:145] for t in range(1, 17)]
    assert pano.parallax([g.astype(np.float64) for g in greys]) == []


def test_plate_leaves_a_crossing_cel_out() -> None:
    world = np.dstack([texture(80, 300, grain=2)] * 3).astype(np.uint8)
    cel = np.full((30, 20, 3), 255, np.uint8)
    images, xs = [], []
    for t in range(12):
        frame = world[:, 15 * t : 15 * t + 100].copy()
        # the cel holds still on screen while the background pans
        frame[25:55, 40:60] = cel
        images.append(frame)
        xs.append(15 * t)
    out, covered = pano.plate(images, xs, [0] * 12)
    assert covered < 0.03
    # three frames show the background from x=30 to 235; in blocks of 8
    assert out.shape[1] == 200
    expected = world[:, 32:232].astype(int)
    # where only three or four frames meet, the cel can be in two of them
    exact = np.abs(out.astype(int) - expected).max(axis=2) <= 1
    assert exact.mean() > 0.98


def test_holds_refuses_a_shift_past_the_frame_both_ways() -> None:
    frame = texture(80, 100)
    assert not pano.holds(frame, frame, 150, -120)


def test_write_jpeg_tries_again_when_turned_away(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = []
    real = pano.Path.write_bytes

    def flaky(self, data: bytes) -> int:
        calls.append(self)
        if len(calls) == 1:
            raise PermissionError("sshfs")
        return real(self, data)

    monkeypatch.setattr(pano.Path, "write_bytes", flaky)
    monkeypatch.setattr(pano, "sleep", lambda _: None)
    out = tmp_path / "shot.jpg"
    pano.write_jpeg(out, np.zeros((8, 8, 3), np.uint8))
    assert out.exists() and len(calls) == 2
    assert not list(tmp_path.glob(".*.part"))


def test_nan_median_matches_numpy() -> None:
    rng = np.random.default_rng(3)
    stack = rng.random((7, 5, 6, 3)).astype(np.float32)
    stack[rng.random((7, 5, 6)) < 0.4] = np.nan
    stack[:, 0, 0] = np.nan
    count = (~np.isnan(stack[..., 0])).sum(axis=0)
    with np.errstate(all="ignore"), pytest.warns(RuntimeWarning):
        expected = np.nanmedian(stack, axis=0)
    np.testing.assert_allclose(
        pano.nan_median(stack, count), expected, equal_nan=True
    )


def run_of(start: float, img_first, img_last, xs) -> object:
    return pano.Pan(
        times=[start + i / 24 for i in range(len(xs))],
        xs=list(xs),
        ys=[0.0] * len(xs),
        first=img_first,
        last=img_last,
    )


def test_join_carries_a_pan_on_across_a_cutaway() -> None:
    world = texture(80, 300, grain=2).astype(np.float32)
    before = run_of(0, world[:, 0:100], world[:, 40:140], [0, 20, 40])
    # a cutaway of a second, then the picture carries on 12 further
    after = run_of(1.2, world[:, 52:152], world[:, 92:192], [0, 20, 40])
    (joined,) = pano.join(iter([before, after]))
    assert joined.xs == pytest.approx([0, 20, 40, 52, 72, 92], abs=0.5)
    assert len(joined.times) == 6


def test_join_leaves_another_shot_alone() -> None:
    world = texture(80, 300, grain=2).astype(np.float32)
    other = texture(80, 100, seed=9, grain=2).astype(np.float32)
    before = run_of(0, world[:, 0:100], world[:, 40:140], [0, 20, 40])
    after = run_of(1.2, other, other, [0, 20, 40])
    assert len(list(pano.join(iter([before, after])))) == 2


def test_join_leaves_a_long_break_alone() -> None:
    world = texture(80, 300, grain=2).astype(np.float32)
    before = run_of(0, world[:, 0:100], world[:, 40:140], [0, 20, 40])
    after = run_of(9, world[:, 52:152], world[:, 92:192], [0, 20, 40])
    assert len(list(pano.join(iter([before, after])))) == 2


def test_halves_too_short_alone_make_a_pan_joined() -> None:
    world = texture(80, 400, grain=2).astype(np.float32)

    def frame(x: int) -> np.ndarray:
        return world[:, x : x + 100].copy()

    cut = texture(80, 100, seed=5, grain=2).astype(np.float32)
    steps = [pano.Step(0, 0, 0, False, frame(0))]
    for t in range(1, 3):
        steps.append(pano.Step(t / 24, -8, 0, True, frame(8 * t)))
    # one flash frame of something else, then the pan goes on
    steps.append(pano.Step(3 / 24, 0, 0, False, cut))
    steps.append(pano.Step(4 / 24, 0, 0, False, frame(24)))
    for t in range(5, 7):
        steps.append(pano.Step(t / 24, -8, 0, True, frame(24 + 8 * (t - 4))))
    steps.append(pano.Step(7 / 24, 0, 0, False, cut))
    # each half goes 16, the whole 40: only joined is it past 0.25
    assert not list(pano.find_pans(iter(steps[:4]), CROP, 0.25))
    (found,) = pano.find_pans(iter(steps), CROP, 0.25)
    assert max(found.xs) - min(found.xs) == pytest.approx(40, abs=0.5)


def test_compose_keeps_a_diagonal_pan_whole() -> None:
    world = np.dstack([texture(300, 300, grain=2)] * 3).astype(np.uint8)
    spots = [(0, 0), (60, 50), (120, 100)]
    images = [world[y : y + 80, x : x + 100] for x, y in spots]
    out = pano.compose(
        images, [x for x, _ in spots], [y for _, y in spots], "nearest"
    )
    # every frame's picture is there, the corners no frame showed black
    assert out.shape == (180, 220, 3)
    assert not out[0, -1].any() and not out[-1, 0].any()
    assert np.array_equal(out[100:180, 120:220], world[100:180, 120:220])


def test_pick_takes_every_frame_of_a_diagonal() -> None:
    n = 41
    straight = pano.Pan(
        times=[i / 24 for i in range(n)],
        xs=[i * 2.0 for i in range(n)],
        ys=[0.0] * n,
    )
    diagonal = pano.Pan(
        times=straight.times,
        xs=straight.xs,
        ys=[i * 1.6 for i in range(n)],
    )
    assert len(pano.pick(straight, CROP, 0.5)) < n
    assert pano.pick(diagonal, CROP, 0.5) == list(range(n))


def test_seams_put_a_pan_back_together() -> None:
    world = np.dstack([texture(80, 260, grain=2)] * 3).astype(np.uint8)
    xs = [0, 60, 120, 160]
    images = [world[:, x : x + 100] for x in xs]
    out = pano.compose(images, xs, [0] * len(xs), "seams")
    # cut to blocks of 8
    assert out.shape == (80, 256, 3)
    assert np.mean(np.abs(out.astype(int) - world[:, :256])) < 1


def test_seams_leave_no_gaps_between_many_frames() -> None:
    world = np.dstack([texture(300, 300, grain=2)] * 3).astype(np.uint8)
    spots = [(i * 6, i * 5) for i in range(30)]
    images = [world[y : y + 80, x : x + 100] for x, y in spots]
    out = pano.compose(
        images, [x for x, _ in spots], [y for _, y in spots], "seams"
    )
    h, w = out.shape[:2]
    shown = np.zeros((h, w), bool)
    for x, y in spots:
        shown[y : y + 80, x : x + 100] = True
    # wherever a frame showed the world, it is there, with no holes
    diff = np.abs(out.astype(int) - world[:h, :w])[shown]
    assert np.mean(diff) < 2
    assert np.mean(diff.max(axis=-1) > 40) < 0.001
