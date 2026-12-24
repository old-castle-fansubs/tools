import base64
import io
import json
import os
import shutil
import subprocess
import threading
from collections.abc import Iterator
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
from loader import load

release = load("release")

TZ = release.TZ
MONDAY_EVENING = datetime(2026, 12, 7, 19, 30, tzinfo=TZ)

ASS = """[Script Info]
ScriptType: v4.00+

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Default,Arial,20,&H00FFFFFF,&H000000FF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,2,0,2,10,10,10,1
Style: Series title,Arial,20,&H00FFFFFF,&H000000FF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,2,0,2,10,10,10,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
{events}
"""


def ass(*events: str) -> str:
    return ASS.format(events="\n".join(events))


def dialogue(actor: str, text: str, style: str = "Default") -> str:
    return f"Dialogue: 0,0:00:01.00,0:00:02.00,{style},{actor},0,0,0,,{text}"


class FakeRun:
    """Stands in for release.run: records commands, answers from a table."""

    def __init__(self) -> None:
        self.commands: list[list[str]] = []
        self.inputs: list[str | None] = []
        self.mkv: dict[str, Any] = {}
        self.subtitles: dict[str, str] = {}
        self.returncode = 0
        self.stderr = "refused"

    def __call__(
        self, command: list[str], **kwargs: Any
    ) -> subprocess.CompletedProcess:
        self.commands.append(command)
        self.inputs.append(kwargs.get("input"))
        stdout = ""
        if command[:2] == ["mkvmerge", "-J"]:
            stdout = json.dumps(self.mkv[Path(command[2]).name])
        elif command[0] == "mkvextract":
            stdout = self.subtitles[Path(command[4]).name]
        elif command[:2] == ["ssh", "-G"]:
            stdout = "user dash\nhostname 192.0.2.5\n"
        if kwargs.get("check") and self.returncode:
            raise subprocess.CalledProcessError(self.returncode, command)
        return subprocess.CompletedProcess(
            command, self.returncode, stdout=stdout, stderr=self.stderr
        )

    def ssh_scripts(self) -> list[str]:
        return [c[2] for c in self.commands if c[0] == "ssh" and c[1] != "-G"]


@pytest.fixture(name="fake_run")
def fixture_fake_run(monkeypatch: pytest.MonkeyPatch) -> FakeRun:
    fake = FakeRun()
    monkeypatch.setattr(release, "run", fake)
    return fake


@pytest.fixture(autouse=True)
def fixture_cache(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.setenv("OC_RELEASES", str(tmp_path / "releases"))
    monkeypatch.setenv("OC_SUBS", str(tmp_path / "subs"))
    return tmp_path / "cache" / "oc-release"


def mkv_info(*languages: str) -> dict[str, Any]:
    return {
        "tracks": [
            {"id": 0, "type": "video", "properties": {"language": "jpn"}},
            *(
                {
                    "id": i + 2,
                    "type": "subtitles",
                    "properties": {"language": language},
                }
                for i, language in enumerate(languages)
            ),
        ]
    }


def make_episode(
    directory: Path, number: int, fake_run: FakeRun, title: str
) -> Path:
    path = (
        directory / f"[OldCastle] Show - {number:02d} [ABCD1{number:03X}].mkv"
    )
    path.write_bytes(bytes([number]) * 40_000)
    fake_run.mkv[path.name] = mkv_info("eng", "pol")
    fake_run.subtitles[path.name] = ass(dialogue("[episode title]", title))
    return path


@pytest.fixture(name="batch")
def fixture_batch(tmp_path: Path, fake_run: FakeRun) -> Path:
    directory = tmp_path / "releases" / "show" / "[OldCastle] Show"
    directory.mkdir(parents=True)
    make_episode(directory, 1, fake_run, "The first day")
    make_episode(directory, 2, fake_run, "Episode 2 - A storm")
    return directory


# --- reading the release --------------------------------------------------


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("mon 18:00", datetime(2026, 12, 14, 18, tzinfo=TZ)),
        ("Monday 18:00", datetime(2026, 12, 14, 18, tzinfo=TZ)),
        ("mon 20:00", datetime(2026, 12, 7, 20, tzinfo=TZ)),
        ("tue 9:05", datetime(2026, 12, 8, 9, 5, tzinfo=TZ)),
        ("18:00", datetime(2026, 12, 8, 18, tzinfo=TZ)),
        ("20:00", datetime(2026, 12, 7, 20, tzinfo=TZ)),
        ("2026-12-24 18:00", datetime(2026, 12, 24, 18, tzinfo=TZ)),
        ("now", None),
        (" NOW ", None),
    ],
)
def test_parse_at(text: str, expected: datetime | None) -> None:
    assert release.parse_at(text, MONDAY_EVENING) == expected


@pytest.mark.parametrize(
    "text", ["2026-12-01 18:00", "xyz 18:00", "tomorrow", "25:00"]
)
def test_parse_at_refuses(text: str) -> None:
    with pytest.raises(ValueError):
        release.parse_at(text, MONDAY_EVENING)


@pytest.mark.parametrize(
    ("name", "title", "version", "episode"),
    [
        ("[OldCastle] Cuore - 05 [50801005].mkv", "Cuore", 1, 5),
        ("[OldCastle] Cuore - 26 [E01E201A].mkv", "Cuore", 2, 26),
        ("[OldCastle] Sequence [ABF01000].mkv", "Sequence", 1, None),
        ("[OldCastle-SWS] Lassie - 049 [ABCD1031].mkv", "Lassie", 1, 49),
        # now: a real CRC32, and the version next to the episode
        ("[OldCastle] Cuore - 05 [12345678].mkv", "Cuore", 1, 5),
        ("[OldCastle] Cuore - 05v2 [12345678].mkv", "Cuore", 2, 5),
        ("[OldCastle] Sequence [12345678].mkv", "Sequence", 1, None),
        ("[OldCastle] Sequence v3 [12345678].mkv", "Sequence", 3, None),
    ],
)
def test_names(
    tmp_path: Path, name: str, title: str, version: int, episode: int | None
) -> None:
    path = tmp_path / name
    path.touch()
    assert release.get_project_title(path) == title
    assert release.get_version(name) == version
    assert release.get_episode_number(name) == episode


def test_project_title_of_batch(tmp_path: Path) -> None:
    path = tmp_path / "[OldCastle] Monster Hunter Stories Ride On - 049-075"
    path.mkdir()
    assert release.get_project_title(path) == "Monster Hunter Stories Ride On"


def test_version_needs_a_crc() -> None:
    with pytest.raises(ValueError):
        release.get_version("[OldCastle] Cuore - 05.mkv")


def test_subtitle_tracks() -> None:
    assert release.get_subtitle_tracks(
        mkv_info("eng", "und", "pol", "jpn")
    ) == [
        (2, "en"),
        (3, None),
        (4, "pl"),
        (5, "ja"),
    ]
    with pytest.raises(ValueError, match="xxx"):
        release.get_subtitle_tracks(mkv_info("xxx"))


@pytest.mark.parametrize(
    ("events", "expected"),
    [
        (
            [dialogue("[episode title]", "A picnic and a farewell.")],
            "A picnic and a farewell.",
        ),
        (
            [dialogue("[title]", r"{\fad(0,500)}Episode 3 – Big\Nnews")],
            "Big news",
        ),
        (
            [
                dialogue("[title]", "The storm"),
                dialogue("[title]", "Episode #4: The storm"),
            ],
            "The storm",
        ),
        ([dialogue("[title]", "Show", style="Series title")], None),
        (
            # baked effects: a title drawn in shapes, a fade begun earlier
            [
                dialogue(
                    "[episode title]",
                    r"{\t(-13,1730,\alpha&H00&)\p1}m 0 0 l 9 9",
                ),
                dialogue(
                    "[episode title]",
                    r"{\t(-55,1688,\alpha&H00&)}From the Sea",
                ),
            ],
            "From the Sea",
        ),
        ([dialogue("", "Hello")], None),
    ],
)
def test_find_episode_title(events: list[str], expected: str | None) -> None:
    assert release.find_episode_title(ass(*events)) == expected


def test_read_release(batch: Path) -> None:
    result = release.read_release(batch)
    assert result.name == "[OldCastle] Show"
    assert result.project == "Show"
    assert result.is_batch
    assert result.source == str(batch)
    assert [file.episode_number for file in result.files] == [1, 2]
    assert [file.episode_title for file in result.files] == [
        "The first day",
        "A storm",
    ]
    assert result.files[0].languages == ["en", "pl"]


def test_read_release_untagged_subtitles(
    tmp_path: Path, fake_run: FakeRun
) -> None:
    path = tmp_path / "[OldCastle] Sequence [ABF01000].mkv"
    path.touch()
    fake_run.mkv[path.name] = mkv_info("und")
    fake_run.subtitles[path.name] = ass(dialogue("[title]", "Sequence"))
    (file,) = release.read_release(path).files
    assert file.languages == []
    assert file.episode_title == "Sequence"


# --- torrent and the workspace -------------------------------------------


def test_torrent_makes_a_workspace(batch: Path, fixture_cache: Path) -> None:
    workspace = release.step_torrent(batch)
    made = workspace.load()
    assert workspace.dir == fixture_cache / made.id
    assert len(made.info_hash) == 40
    assert made.magnet.startswith(f"magnet:?xt=urn:btih:{made.info_hash}")
    assert workspace.torrent_path.exists()
    assert [f.name for f in fixture_cache.iterdir()] == [made.id]


def test_torrent_reuses_the_workspace(
    batch: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = release.step_torrent(batch)
    monkeypatch.setattr(
        release, "build_torrent", lambda *_: pytest.fail("hashed again")
    )
    assert release.step_torrent(batch) == first


def test_torrent_again_after_the_files_change(batch: Path) -> None:
    first = release.step_torrent(batch).load()
    (batch / next(iter(sorted(p.name for p in batch.iterdir())))).write_bytes(
        b"changed" * 1000
    )
    second = release.step_torrent(batch).load()
    assert second.info_hash != first.info_hash


def test_resolve(batch: Path) -> None:
    workspace = release.step_torrent(batch)
    assert release.resolve(workspace.dir.name) == workspace
    assert release.resolve(str(batch)) == workspace


def test_resolve_unknown(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="no release"):
        release.resolve("0badc0de")
    with pytest.raises(ValueError, match="release torrent"):
        release.resolve(str(tmp_path))


# --- check ------------------------------------------------------------------


def test_check(batch: Path, fake_run: FakeRun) -> None:
    workspace = release.step_torrent(batch)
    release.step_check(workspace)
    (script,) = fake_run.ssh_scripts()
    assert "add_release --check -" in script
    payload = json.loads(fake_run.inputs[-1] or "")
    assert payload["project"] == "Show"
    assert payload["links"] == [workspace.load().magnet]
    assert len(payload["files"]) == 2


def test_check_refused(batch: Path, fake_run: FakeRun) -> None:
    workspace = release.step_torrent(batch)
    fake_run.returncode = 1
    with pytest.raises(RuntimeError, match="refuses"):
        release.step_check(workspace)


# --- seed ---------------------------------------------------------------------


class FakeTransmission:
    def __init__(self, states: list[dict[str, Any] | None]) -> None:
        self.states = states
        self.calls: list[str] = []
        self.added: dict[str, Any] = {}

    def get(self, _info_hash: str) -> dict[str, Any] | None:
        return self.states.pop(0) if len(self.states) > 1 else self.states[0]

    def call(self, method: str, **arguments: Any) -> Any:
        self.calls.append(method)
        if method == "torrent-add":
            self.added = arguments
        return {}


def torrent(status: int, done: float, error: int = 0) -> dict[str, Any]:
    return {
        "status": status,
        "percentDone": done,
        "recheckProgress": 0.5,
        "error": error,
        "errorString": "broken" if error else "",
    }


def rsyncs(fake_run: FakeRun) -> list[list[str]]:
    return [c for c in fake_run.commands if c[0] == "rsync"]


def test_seed_already_seeding(batch: Path, fake_run: FakeRun) -> None:
    workspace = release.step_torrent(batch)
    transmission = FakeTransmission([torrent(6, 1.0)])
    release.step_seed(workspace, transmission, sleep=lambda _: None)
    assert transmission.calls == ["torrent-reannounce"]
    assert rsyncs(fake_run) == []


def test_seed_new(batch: Path, fake_run: FakeRun) -> None:
    workspace = release.step_torrent(batch)
    transmission = FakeTransmission(
        [None, torrent(2, 0.0), torrent(2, 0.5), torrent(6, 1.0)]
    )
    release.step_seed(workspace, transmission, sleep=lambda _: None)
    assert transmission.calls == ["torrent-add"]
    assert transmission.added["download-dir"] == "/data/oc/releases/show"
    (rsync,) = rsyncs(fake_run)
    assert rsync[-2:] == [str(batch), "frost:/volume1/data/oc/releases/show/"]


def test_seed_an_episode_where_it_lies(batch: Path, fake_run: FakeRun) -> None:
    episode = batch / "[OldCastle] Show - 01 [ABCD1001].mkv"
    workspace = release.step_torrent(episode)
    transmission = FakeTransmission([None, torrent(6, 1.0)])
    release.step_seed(workspace, transmission, sleep=lambda _: None)
    place = "show/[OldCastle] Show"
    assert transmission.added["download-dir"] == f"/data/oc/releases/{place}"
    (rsync,) = rsyncs(fake_run)
    assert rsync[-1] == f"frost:/volume1/data/oc/releases/{place}/"


def test_seed_refuses_a_release_outside_the_shows(
    tmp_path: Path, fake_run: FakeRun
) -> None:
    stray = make_episode(tmp_path, 3, fake_run, "Lost")
    workspace = release.step_torrent(stray)
    transmission = FakeTransmission([None])
    with pytest.raises(ValueError, match="move it there first"):
        release.step_seed(workspace, transmission, sleep=lambda _: None)
    assert rsyncs(fake_run) == []


@pytest.mark.parametrize(
    ("which", "expected"),
    [
        ("1", "[OldCastle] Show/[OldCastle] Show - 01 [ABCD1001].mkv"),
        ("02", "[OldCastle] Show/[OldCastle] Show - 02 [ABCD1002].mkv"),
        ("batch", "[OldCastle] Show"),
    ],
)
def test_find_release(batch: Path, which: str, expected: str) -> None:
    assert release.find_release("show", which) == batch.parent / expected


@pytest.mark.parametrize(
    ("slug", "which", "error"),
    [
        ("nope", "1", "the shows are show"),
        ("show", "7", "0 of episode 7"),
        ("show", "first", "neither an episode number"),
    ],
)
def test_find_release_refuses(
    batch: Path, slug: str, which: str, error: str
) -> None:
    with pytest.raises(ValueError, match=error):
        release.find_release(slug, which)


def test_seed_incomplete_verifies_again(
    batch: Path, fake_run: FakeRun
) -> None:
    workspace = release.step_torrent(batch)
    transmission = FakeTransmission([torrent(4, 0.5), torrent(6, 1.0)])
    release.step_seed(workspace, transmission, sleep=lambda _: None)
    assert transmission.calls == ["torrent-verify"]
    assert len(rsyncs(fake_run)) == 1


def test_seed_missing_data(batch: Path, fake_run: FakeRun) -> None:
    workspace = release.step_torrent(batch)
    transmission = FakeTransmission([None, torrent(4, 0.25)])
    with pytest.raises(RuntimeError, match="does not have all the data"):
        release.step_seed(workspace, transmission, sleep=lambda _: None)


def test_seed_error(batch: Path, fake_run: FakeRun) -> None:
    workspace = release.step_torrent(batch)
    transmission = FakeTransmission([None, torrent(0, 0.0, error=3)])
    with pytest.raises(RuntimeError, match="transmission: broken"):
        release.step_seed(workspace, transmission, sleep=lambda _: None)


def test_seed_ignores_tracker_warnings(batch: Path, fake_run: FakeRun) -> None:
    # nyaa's tracker turns a torrent away until it is posted there
    workspace = release.step_torrent(batch)
    transmission = FakeTransmission(
        [None, torrent(2, 0.5, error=2), torrent(6, 1.0, error=2)]
    )
    release.step_seed(workspace, transmission, sleep=lambda _: None)
    assert transmission.calls == ["torrent-add"]


# --- upload -------------------------------------------------------------------


@pytest.fixture(name="frost", autouse=True)
def fixture_frost(monkeypatch: pytest.MonkeyPatch) -> FakeTransmission:
    frost = FakeTransmission([None])
    monkeypatch.setattr(release, "frost_transmission", lambda: frost)
    return frost


def test_upload_hands_the_site_the_torrent_and_date(
    batch: Path, fake_run: FakeRun
) -> None:
    workspace = release.step_torrent(batch)
    at = datetime(2026, 12, 25, 19, tzinfo=TZ)

    release.step_upload(workspace, at)

    (script,) = fake_run.ssh_scripts()
    assert "add_release -" in script
    assert "--check" not in script
    assert script.startswith("sudo -u svc-oldcastle")
    payload = json.loads(fake_run.inputs[-1] or "")
    assert payload["release_date"] == "2026-12-25T19:00:00+01:00"
    assert payload["links"] == [workspace.load().magnet]
    assert base64.b64decode(payload["torrent"]) == (
        workspace.torrent_path.read_bytes()
    )


def test_upload_now(batch: Path, fake_run: FakeRun) -> None:
    workspace = release.step_torrent(batch)

    release.step_upload(workspace, None, now=MONDAY_EVENING)

    payload = json.loads(fake_run.inputs[-1] or "")
    assert payload["release_date"] == MONDAY_EVENING.isoformat()


def test_upload_refused(batch: Path, fake_run: FakeRun) -> None:
    workspace = release.step_torrent(batch)
    fake_run.returncode = 1
    with pytest.raises(RuntimeError, match="refuses"):
        release.step_upload(workspace, None)


def test_upload_of_a_moved_release_points_at_the_admin(
    batch: Path, fake_run: FakeRun
) -> None:
    workspace = release.step_torrent(batch)
    fake_run.returncode = 1
    fake_run.stderr = "CommandError: the site already has this torrent: X"
    with pytest.raises(RuntimeError, match="change its date in the site"):
        release.step_upload(workspace, None)


@pytest.mark.parametrize(
    ("at", "expected"),
    [
        (None, "now"),
        (
            datetime(2026, 12, 25, 19, tzinfo=TZ),
            "Fri 2026-12-25 19:00 CET (18:00 UTC)",
        ),
        (
            datetime(2027, 7, 5, 18, tzinfo=TZ),
            "Mon 2027-07-05 18:00 CEST (16:00 UTC)",
        ),
    ],
)
def test_describe_at_shows_both_clocks(
    at: datetime | None, expected: str
) -> None:
    assert release.describe_at(at) == expected


def test_status(
    batch: Path, fake_run: FakeRun, frost: FakeTransmission
) -> None:
    workspace = release.step_torrent(batch)
    frost.states = [torrent(6, 1.0)]

    status = release.step_status(workspace)

    assert status["seeded"] is True
    assert "add_release --check -" in fake_run.ssh_scripts()[-1]


# --- prepare --------------------------------------------------------------------


@pytest.fixture(name="steps")
def fixture_steps(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    calls: list[Any] = []
    for name in ["check", "seed"]:
        monkeypatch.setattr(
            release, f"step_{name}", lambda _w, name=name: calls.append(name)
        )
    monkeypatch.setattr(
        release, "step_upload", lambda _w, at: calls.append(("upload", at))
    )
    return calls


def test_prepare_until_seed(batch: Path, steps: list[Any]) -> None:
    release.prepare(batch, None, until="seed", yes=False)
    assert steps == ["check", "seed"]


def test_prepare_with_a_time(batch: Path, steps: list[Any]) -> None:
    at = datetime(2026, 12, 14, 18, tzinfo=TZ)
    release.prepare(batch, at, until="upload", yes=True)
    assert steps == ["check", "seed", ("upload", at)]


def test_prepare_now(batch: Path, steps: list[Any]) -> None:
    release.prepare(batch, None, until="upload", yes=True)
    assert steps == ["check", "seed", ("upload", None)]


def test_prepare_declined(
    batch: Path, steps: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda _: "n")
    release.prepare(batch, None, until="upload", yes=False)
    assert steps == ["check", "seed"]


# --- errors -------------------------------------------------------------------


def test_confirm_without_a_terminal(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("sys.stdin", io.StringIO(""))
    with pytest.raises(RuntimeError, match="pass -y"):
        release.confirm("Publish it now?", yes=False)
    assert release.confirm("Publish it now?", yes=True)


@pytest.mark.parametrize(
    ("error", "message"),
    [
        (RuntimeError("the site refuses the release"), "release: the site"),
        (ValueError("bad --at"), "release: bad --at"),
        (FileNotFoundError("no such file"), "release: no such file"),
        (
            subprocess.CalledProcessError(1, ["rsync", "a b"]),
            "release: rsync 'a b' failed",
        ),
        (KeyboardInterrupt(), "release: interrupted"),
    ],
)
def test_errors_end_in_one_line(
    monkeypatch: pytest.MonkeyPatch, error: BaseException, message: str
) -> None:
    def fail(_args: Any) -> None:
        raise error

    monkeypatch.setattr(release, "run_mode", fail)
    monkeypatch.setattr("sys.argv", ["release", "status", "x"])
    with pytest.raises(SystemExit) as exit_info:
        release.main()
    assert str(exit_info.value.code).startswith(message)


def test_bugs_still_show_a_traceback(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(_args: Any) -> None:
        raise KeyError("bug")

    monkeypatch.setattr(release, "run_mode", fail)
    monkeypatch.setattr("sys.argv", ["release", "status", "x"])
    with pytest.raises(KeyError):
        release.main()


# --- frost: announce again once out -------------------------------------------

REANNOUNCE = Path(__file__).resolve().parent.parent / "frost" / "reannounce.sh"
OUT = "ab" * 20
NOT_ON_NYAA = "cd" * 20


def feed_entry(info_hash: str, links: str) -> str:
    magnet = f"magnet:?xt=urn:btih:{info_hash.upper()}&amp;amp;dn=x"
    return (
        "<entry><title>A release</title><content type='html'>"
        f"&lt;a href='{magnet}'&gt;Magnet&lt;/a&gt;{links}"
        "</content></entry>"
    )


class FakeFrost:
    """The site's feed and frost's transmission, over HTTP."""

    def __init__(self) -> None:
        self.feed = "<feed>{}</feed>".format(
            feed_entry(OUT, " · &lt;a href='https://nyaa.si/view/42'&gt;")
            + feed_entry(NOT_ON_NYAA, "")
        )
        self.announced_ok = False
        # transmission's error on the torrent: 1 is a tracker's warning
        self.error, self.error_string = 0, ""
        self.calls: list[dict[str, Any]] = []

    def handler(self) -> type[BaseHTTPRequestHandler]:
        frost = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args: Any) -> None:
                pass

            def reply(self, code: int, body: str, **headers: str) -> None:
                self.send_response(code)
                for key, value in headers.items():
                    self.send_header(key, value)
                self.end_headers()
                self.wfile.write(body.encode())

            def do_GET(self) -> None:
                self.reply(200, frost.feed)

            def do_POST(self) -> None:
                length = int(self.headers["Content-Length"])
                call = json.loads(self.rfile.read(length))
                if self.headers.get("X-Transmission-Session-Id") != "s1":
                    self.reply(409, "", **{"X-Transmission-Session-Id": "s1"})
                    return
                frost.calls.append(call)
                torrents = [
                    {
                        "hashString": info_hash,
                        "name": f"Release {info_hash[:2]}",
                        "error": frost.error,
                        "errorString": frost.error_string,
                        "trackerStats": [
                            {
                                "announce": "http://nyaa.tracker.wf:7777/announce",
                                "lastAnnounceSucceeded": frost.announced_ok,
                            },
                            {
                                "announce": "udp://tracker.uw0.xyz:6969",
                                "lastAnnounceSucceeded": True,
                            },
                        ],
                    }
                    for info_hash in call["arguments"].get("ids", [])
                ]
                reply = {
                    "result": "success",
                    "arguments": {"torrents": torrents},
                }
                self.reply(200, json.dumps(reply))

        return Handler


@pytest.fixture(name="frost_http")
def fixture_frost_http() -> Iterator[tuple[FakeFrost, dict[str, str]]]:
    if not (shutil.which("curl") and shutil.which("jq")):
        pytest.skip("needs curl and jq")
    frost = FakeFrost()
    server = ThreadingHTTPServer(("127.0.0.1", 0), frost.handler())
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    env = {
        **os.environ,
        "FEED_URL": f"{base}/feed/",
        "RPC_URL": f"{base}/transmission/rpc",
    }
    yield frost, env
    server.shutdown()


def reannounce(env: dict[str, str]) -> str:
    return subprocess.run(
        ["sh", str(REANNOUNCE)],
        env=env,
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    ).stdout


def test_reannounce_asks_again_for_a_release_on_nyaa(
    frost_http: tuple[FakeFrost, dict[str, str]],
) -> None:
    frost, env = frost_http

    output = reannounce(env)

    get, again = frost.calls
    assert get["method"] == "torrent-get"
    assert get["arguments"]["ids"] == [OUT]  # not the one off nyaa.si
    assert again == {
        "method": "torrent-reannounce",
        "arguments": {"ids": [OUT]},
    }
    assert output == "announced again: Release ab\n"


def test_reannounce_leaves_a_torrent_the_tracker_took(
    frost_http: tuple[FakeFrost, dict[str, str]],
) -> None:
    frost, env = frost_http
    frost.announced_ok = True

    assert reannounce(env) == ""
    assert [call["method"] for call in frost.calls] == ["torrent-get"]


def test_reannounce_asks_again_when_the_tracker_warned(
    frost_http: tuple[FakeFrost, dict[str, str]],
) -> None:
    """nyaa.si's tracker refuses a hash it doesn't know with a warning, and
    transmission counts that announce as a success."""
    frost, env = frost_http
    frost.announced_ok = True
    frost.error = 1
    frost.error_string = "info hash is not authorized with this tracker"

    assert reannounce(env) == "announced again: Release ab\n"
    assert [call["method"] for call in frost.calls] == [
        "torrent-get",
        "torrent-reannounce",
    ]


def test_reannounce_with_nothing_on_nyaa(
    frost_http: tuple[FakeFrost, dict[str, str]],
) -> None:
    frost, env = frost_http
    frost.feed = "<feed>" + feed_entry(NOT_ON_NYAA, "") + "</feed>"

    assert reannounce(env) == ""
    assert frost.calls == []


def test_prepare_heads_each_step(
    batch: Path, steps: list[Any], capsys: pytest.CaptureFixture[str]
) -> None:
    release.prepare(batch, None, until="seed", yes=False)
    err = capsys.readouterr().err
    headings = [line for line in err.splitlines() if line.startswith("[")]
    assert [h.split()[0:2] for h in headings] == [
        ["[1/3]", "torrent"],
        ["[2/3]", "check"],
        ["[3/3]", "seed"],
    ]
    assert "✓ made" in err
    assert err.rstrip().endswith("Done up to seed; nothing public is set up.")


BSUB = """[Script Info]
Title: Show - 01

[Events]

0:00:51.134 0:00:57.220 Episode title | [episode title]
  ja: 初恋
  pl: {\\pos(320,382)}Pierwsza miłość
  en: {\\pos(320,382)\\t(300,2043,\\alpha&H00&)}First Love
  postprocess: water_in()

0:23:20.524 0:23:22.985 Episode title | [episode title]
  en: From the Sea, with Love
"""


def test_bsub_episode_title() -> None:
    assert release.bsub_episode_title(BSUB) == "First Love"
    assert release.bsub_episode_title(BSUB.replace("  en: {", "  xx: {")) == (
        "Pierwsza miłość"
    )


def test_read_release_takes_the_title_from_the_bsub(
    batch: Path, tmp_path: Path
) -> None:
    show = tmp_path / "subs" / "show"
    show.mkdir(parents=True)
    (show / "01.bsub").write_text(BSUB)
    titles = [f.episode_title for f in release.read_release(batch).files]
    assert titles == ["First Love", "A storm"]
