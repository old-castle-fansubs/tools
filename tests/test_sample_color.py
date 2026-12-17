from loader import load

sample_color = load("sample-color")


def test_parse_time() -> None:
    assert sample_color.parse_time("0:00:55.150") == 55150
    assert sample_color.parse_time("1:02.5") == 62500
    assert sample_color.parse_time("3") == 3000


def test_colors_round_trip() -> None:
    assert sample_color.parse_color("&HFEE3E6&") == (0xE6, 0xE3, 0xFE)
    assert sample_color.ass_color((0xE6, 0xE3, 0xFE)) == "&HFEE3E6&"
    assert sample_color.ass_color((-3, 300, 10.4)) == "&H0AFF00&"


def test_matched_scales_from_the_first_sample() -> None:
    frames = [(0, (100.0, 200.0, 50.0)), (42, (50.0, 100.0, 25.0))]
    assert sample_color.matched(frames, (200, 200, 100)) == [
        (0, (200.0, 200.0, 100.0)),
        (42, (100.0, 100.0, 50.0)),
    ]


def test_offsets_fall_halfway_before_each_frame() -> None:
    frames = [(1042, (0, 0, 0)), (1084, (0, 0, 0)), (1126, (0, 0, 0))]
    assert sample_color.to_offsets(frames, 1000) == [
        (21, "&H000000&"),
        (63, "&H000000&"),
        (105, "&H000000&"),
    ]


def test_tags_skip_unchanged_frames() -> None:
    pairs = [(0, "&H000000&"), (42, "&H000000&"), (84, "&H010101&")]
    assert sample_color.tags(pairs) == (
        "\\t(0,1,\\1c&H000000&)\\t(84,85,\\1c&H010101&)"
    )


def test_parse_size() -> None:
    assert sample_color.parse_size("11") == (11, 11)
    assert sample_color.parse_size("580x200") == (580, 200)


def test_average_overlays_and_skips_white() -> None:
    pixels = bytes([100, 200, 50, 255, 255, 255])
    assert sample_color.average(pixels) == (177.5, 227.5, 152.5)
    assert sample_color.average(pixels, skip_white=0.9) == (100, 200, 50)
    assert sample_color.average(pixels, overlay=True, skip_white=0.9) == (
        200,
        255,
        100,
    )
