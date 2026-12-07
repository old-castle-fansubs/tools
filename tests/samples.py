"""Small .ass files to test with."""

STYLE_FORMAT = (
    "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, "
    "OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, "
    "ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, "
    "MarginL, MarginR, MarginV, Encoding"
)
EVENT_FORMAT = (
    "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, "
    "Effect, Text"
)


def style(
    name: str, font: str = "Arial", bold: int = 0, italic: int = 0
) -> str:
    return (
        f"Style: {name},{font},20,&H00FFFFFF,&H000000FF,&H00000000,"
        f"&H00000000,{bold},{italic},0,0,100,100,0,0,1,2,0,2,10,10,10,1"
    )


def event(
    start: str,
    end: str,
    text: str,
    actor: str = "",
    style_name: str = "Default",
    kind: str = "Dialogue",
) -> str:
    return f"{kind}: 0,{start},{end},{style_name},{actor},0,0,0,,{text}"


def ass(
    *events: str,
    info: dict[str, str] | None = None,
    styles: list[str] | None = None,
) -> str:
    info_lines = [f"{key}: {value}" for key, value in (info or {}).items()]
    return "\n".join(
        [
            "[Script Info]",
            "ScriptType: v4.00+",
            *info_lines,
            "",
            "[V4+ Styles]",
            STYLE_FORMAT,
            *(styles or [style("Default")]),
            "",
            "[Events]",
            EVENT_FORMAT,
            *events,
            "",
        ]
    )
