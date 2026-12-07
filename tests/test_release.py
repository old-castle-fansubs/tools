import io
import json
import subprocess
from datetime import datetime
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
        self.on_scp: Any = None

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
        elif command[0] == "scp" and self.on_scp:
            self.on_scp(Path(command[-2]))
        elif command[:2] == ["ssh", "-G"]:
            stdout = "user dash\nhostname 192.0.2.5\n"
        if kwargs.get("check") and self.returncode:
            raise subprocess.CalledProcessError(self.returncode, command)
        return subprocess.CompletedProcess(
            command, self.returncode, stdout=stdout, stderr="refused"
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
    directory = tmp_path / "[OldCastle] Show"
    directory.mkdir()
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
    assert release.get_subtitle_tracks(mkv_info("eng", "und", "pol")) == [
        (2, "en"),
        (3, None),
        (4, "pl"),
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

    def get(self, _info_hash: str) -> dict[str, Any] | None:
        return self.states.pop(0) if len(self.states) > 1 else self.states[0]

    def call(self, method: str, **_arguments: Any) -> Any:
        self.calls.append(method)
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
    (rsync,) = rsyncs(fake_run)
    assert rsync[-2:] == [str(batch), "frost:/volume1/data/oc/releases/"]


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


# --- stage --------------------------------------------------------------------


def test_stage_with_a_time(batch: Path, fake_run: FakeRun) -> None:
    workspace = release.step_torrent(batch)
    made = workspace.load()
    uploaded: dict[str, str] = {}
    fake_run.on_scp = lambda path: uploaded.update(
        {p.name: p.read_text(errors="replace") for p in path.iterdir()}
    )
    at = datetime(2026, 12, 14, 18, tzinfo=TZ)

    release.step_stage(workspace, at)

    unit = f"oc-release-{made.id}"
    assert sorted(uploaded) == sorted(
        [
            "release.json",
            "release.py",
            "release.torrent",
            f"{unit}.service",
            f"{unit}.timer",
        ]
    )
    assert (
        "OnCalendar=2026-12-14 18:00:00 Europe/Warsaw"
        in uploaded[f"{unit}.timer"]
    )
    assert "Persistent=true" in uploaded[f"{unit}.timer"]
    service = uploaded[f"{unit}.service"]
    assert "User=svc-oldcastle" in service
    assert f"WorkingDirectory=/srv/oldcastle/releases/{made.id}" in service
    assert "nebula-publish ." in service
    assert "Restart=on-failure" in service
    script = fake_run.ssh_scripts()[-1]
    assert f"systemctl enable {unit}.timer" in script
    assert "systemd-analyze calendar" in script


def test_stage_without_a_time_drops_the_timer(
    batch: Path, fake_run: FakeRun
) -> None:
    workspace = release.step_torrent(batch)
    unit = f"oc-release-{workspace.load().id}"
    release.step_stage(workspace, None)
    script = fake_run.ssh_scripts()[-1]
    assert f"disable --now {unit}.timer" in script
    assert f"enable {unit}.timer" not in script


# --- publish ------------------------------------------------------------------


@pytest.fixture(name="frost", autouse=True)
def fixture_frost(monkeypatch: pytest.MonkeyPatch) -> FakeTransmission:
    frost = FakeTransmission([None])
    monkeypatch.setattr(release, "frost_transmission", lambda: frost)
    return frost


def test_publish_starts_the_service(
    batch: Path, fake_run: FakeRun, frost: FakeTransmission
) -> None:
    workspace = release.step_torrent(batch)
    release.step_publish(workspace, only=[], dry_run=False)
    assert frost.calls == ["torrent-reannounce"]
    script = fake_run.ssh_scripts()[-1]
    assert (
        f"systemctl start oc-release-{workspace.load().id}.service" in script
    )
    assert "not staged" in script


def test_publish_only_and_dry_run(
    batch: Path, fake_run: FakeRun, frost: FakeTransmission
) -> None:
    workspace = release.step_torrent(batch)
    release.step_publish(workspace, only=["nyaa.si"], dry_run=True)
    assert frost.calls == []
    script = fake_run.ssh_scripts()[-1]
    assert "systemd-run --wait --pipe" in script
    assert "--uid=svc-oldcastle" in script
    assert "--only=nyaa.si --dry-run" in script


def test_publish_away_from_frost(
    batch: Path,
    fake_run: FakeRun,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def unreachable() -> Any:
        raise ConnectionError("no route to host")

    monkeypatch.setattr(release, "frost_transmission", unreachable)
    workspace = release.step_torrent(batch)
    release.step_publish(workspace, only=[], dry_run=False)
    assert "`release seed" in capsys.readouterr().err


def test_publish_failed(batch: Path, fake_run: FakeRun) -> None:
    workspace = release.step_torrent(batch)
    fake_run.returncode = 3
    with pytest.raises(RuntimeError, match="release status"):
        release.step_publish(workspace, only=[], dry_run=False)


# --- what nebula runs -------------------------------------------------------


@pytest.fixture(name="staged")
def fixture_staged(batch: Path, tmp_path: Path) -> Path:
    workspace = release.step_torrent(batch)
    directory = tmp_path / "staged"
    directory.mkdir()
    (directory / "release.json").write_text(workspace.release_path.read_text())
    (directory / "release.torrent").write_bytes(
        workspace.torrent_path.read_bytes()
    )
    return directory


class FakePublisher:
    def __init__(self, sites: "FakeSites", name: str, url: str) -> None:
        self.sites = sites
        self.name = name
        self.url = url

    def publish(
        self, _release: Any, _torrent: Path, state: dict, dry_run: bool
    ) -> str:
        if self.name in self.sites.down:
            raise RuntimeError(f"{self.name} is down")
        self.sites.posts.append(self.name)
        if self.name == "oldcastle.moe":
            self.sites.site_states.append(
                {**json.loads(json.dumps(state)), "dry_run": dry_run}
            )
            return ""
        return "" if dry_run else self.url


class FakeSites:
    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.down: set[str] = set()
        self.posts: list[str] = []
        self.site_states: list[dict[str, Any]] = []
        fakes = [
            FakePublisher(self, "nyaa.si", "https://nyaa.si/view/1"),
            FakePublisher(self, "other", "https://other/2"),
            FakePublisher(self, "oldcastle.moe", ""),
        ]
        monkeypatch.setattr(release, "publishers", lambda: fakes)


def test_publishers() -> None:
    assert [cls.name for cls in release.Publisher.registry] == [
        "nyaa.si",
        "anidex.info",
        "oldcastle.moe",
    ]
    assert [p.name for p in release.publishers()] == [
        "nyaa.si",
        "oldcastle.moe",
    ]


def test_disabling_a_publisher(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(release.Nyaa, "enabled", False)
    assert [p.name for p in release.publishers()] == ["oldcastle.moe"]


def test_only_offers_enabled_publishers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "sys.argv", ["release", "publish", "x", "--only", "anidex.info"]
    )
    with pytest.raises(SystemExit):
        release.parse_args()


def test_nebula_publish(staged: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    sites = FakeSites(monkeypatch)
    release.nebula_publish(staged, only=[], dry_run=False)

    assert sites.posts == ["nyaa.si", "other", "oldcastle.moe"]
    (site,) = sites.site_states
    assert list(site["links"].values()) == [
        "https://nyaa.si/view/1",
        "https://other/2",
    ]
    state = json.loads((staged / "state.json").read_text())
    assert state["links"] == {
        "nyaa.si": "https://nyaa.si/view/1",
        "other": "https://other/2",
    }


def test_nebula_publish_retries_only_what_failed(
    staged: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sites = FakeSites(monkeypatch)
    sites.down = {"nyaa.si"}
    with pytest.raises(SystemExit, match="nyaa.si"):
        release.nebula_publish(staged, only=[], dry_run=False)
    assert sites.posts == ["other", "oldcastle.moe"]

    sites.down = set()
    release.nebula_publish(staged, only=[], dry_run=False)
    assert sites.posts == [
        "other",
        "oldcastle.moe",
        "nyaa.si",
        "oldcastle.moe",
    ]

    first, second = sites.site_states
    assert first["release_date"] == second["release_date"]
    assert len(second["links"]) == 2


def test_nebula_publish_site_down(
    staged: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sites = FakeSites(monkeypatch)
    sites.down = {"oldcastle.moe"}
    with pytest.raises(SystemExit, match="oldcastle.moe"):
        release.nebula_publish(staged, only=[], dry_run=False)
    sites.down = set()
    release.nebula_publish(staged, only=[], dry_run=False)
    assert sites.posts == ["nyaa.si", "other", "oldcastle.moe"]


def test_nebula_publish_only(
    staged: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sites = FakeSites(monkeypatch)
    release.nebula_publish(staged, only=["other"], dry_run=False)
    assert sites.posts == ["other"]


def test_nebula_publish_dry_run_keeps_nothing(
    staged: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sites = FakeSites(monkeypatch)
    release.nebula_publish(staged, only=[], dry_run=True)
    assert sites.posts == ["nyaa.si", "other", "oldcastle.moe"]
    assert sites.site_states[0]["dry_run"] is True
    assert not (staged / "state.json").exists()


def staged_release(staged: Path) -> Any:
    return release.Release.from_dict(
        json.loads((staged / "release.json").read_text())
    )


def test_nyaa(staged: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import requests

    sent: dict[str, Any] = {}

    class Response:
        def raise_for_status(self) -> None:
            pass

        def json(self) -> dict[str, Any]:
            return {"url": "https://nyaa.si/view/9"}

    def post(url: str, **kwargs: Any) -> Response:
        sent.update(kwargs, url=url)
        return Response()

    monkeypatch.setattr(requests, "post", post)
    monkeypatch.setenv("NYAA_SI_USER", "user")
    monkeypatch.setenv("NYAA_SI_PASS", "pass")

    url = release.Nyaa().publish(
        staged_release(staged), staged / "release.torrent", {}, False
    )

    assert url == "https://nyaa.si/view/9"
    assert sent["url"] == "https://nyaa.si/api/upload"
    assert sent["auth"] == ("user", "pass")
    data = json.loads(sent["data"]["torrent_data"])
    assert data["name"] == "[OldCastle] Show"
    assert data["category"] == "1_2"
    assert data["complete"] is True


def test_site(staged: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[list[str], dict[str, Any]]] = []
    monkeypatch.setattr(
        release,
        "run",
        lambda command, **kwargs: calls.append((command, kwargs)),
    )
    state = {
        "release_date": "2026-12-14T18:00:00+01:00",
        "links": {"nyaa.si": "https://nyaa.si/view/1"},
    }

    url = release.Site().publish(
        staged_release(staged), staged / "release.torrent", state, True
    )

    assert url == ""
    ((command, kwargs),) = calls
    assert command[-3:] == ["add_release", "-", "--check"]
    payload = json.loads(kwargs["input"])
    assert payload["release_date"] == state["release_date"]
    assert payload["links"][1:] == ["https://nyaa.si/view/1"]


def test_dry_run_sends_nothing(
    staged: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import requests

    monkeypatch.setattr(
        requests, "post", lambda *_, **__: pytest.fail("posted")
    )
    for publisher in [release.Nyaa(), release.Anidex()]:
        result = publisher.publish(
            staged_release(staged), staged / "release.torrent", {}, True
        )
        assert result == ""


# --- prepare, cancel ------------------------------------------------------------


@pytest.fixture(name="steps")
def fixture_steps(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    calls: list[Any] = []
    for name in ["check", "seed"]:
        monkeypatch.setattr(
            release, f"step_{name}", lambda _w, name=name: calls.append(name)
        )
    monkeypatch.setattr(
        release, "step_stage", lambda _w, at: calls.append(("stage", at))
    )
    monkeypatch.setattr(
        release,
        "step_publish",
        lambda _w, only, dry_run: calls.append(("publish", only, dry_run)),
    )
    return calls


def test_prepare_until_seed(batch: Path, steps: list[Any]) -> None:
    release.prepare(batch, None, until="seed", yes=False)
    assert steps == ["check", "seed"]


def test_prepare_until_stage_sets_no_time(
    batch: Path, steps: list[Any]
) -> None:
    at = datetime(2026, 12, 14, 18, tzinfo=TZ)
    release.prepare(batch, at, until="stage", yes=False)
    assert steps == ["check", "seed", ("stage", None)]


def test_prepare_with_a_time(batch: Path, steps: list[Any]) -> None:
    at = datetime(2026, 12, 14, 18, tzinfo=TZ)
    release.prepare(batch, at, until="publish", yes=True)
    assert steps == ["check", "seed", ("stage", at)]


def test_prepare_now(batch: Path, steps: list[Any]) -> None:
    release.prepare(batch, None, until="publish", yes=True)
    assert steps == ["check", "seed", ("stage", None), ("publish", [], False)]


def test_prepare_declined(
    batch: Path, steps: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda _: "n")
    release.prepare(batch, None, until="publish", yes=False)
    assert steps == ["check", "seed"]


def test_cancel_script() -> None:
    script = release.cancel_script("30fc302b")
    assert "disable --now oc-release-30fc302b.timer" in script
    assert "rm -rf /srv/oldcastle/releases/30fc302b" in script
    with pytest.raises(ValueError):
        release.cancel_script("../etc")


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
    monkeypatch.setattr("sys.argv", ["release", "list"])
    with pytest.raises(SystemExit) as exit_info:
        release.main()
    assert str(exit_info.value.code).startswith(message)


def test_bugs_still_show_a_traceback(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(_args: Any) -> None:
        raise KeyError("bug")

    monkeypatch.setattr(release, "run_mode", fail)
    monkeypatch.setattr("sys.argv", ["release", "list"])
    with pytest.raises(KeyError):
        release.main()


def test_restaging_keeps_what_was_published(batch: Path) -> None:
    made = release.read_release(batch)
    script = release.stage_script(made, "/tmp/staging", None)
    target = f"/srv/oldcastle/releases/{made.id}"
    assert "state.json" not in script
    assert f"rm -rf {target}" not in script
