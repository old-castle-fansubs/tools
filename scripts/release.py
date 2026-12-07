# /// script
# requires-python = ">=3.13"
# dependencies = [
#     "ass-parser==1.0",
#     "ass-tag-parser==2.4.1",
#     "requests==2.34.2",
#     "torf==4.3.1",
# ]
#
# [tool.uv]
# exclude-newer = "2026-11-25T00:00:00Z"
# ///
"""Release a file or a batch directory on nyaa.si and the site.

    release prepare "[OldCastle] Title - 05 [ABCD1005].mkv" --at "mon 18:00"

A release goes out in steps. Each step can be run on its own, checks what
is already done and does only the rest, so running one again is always
safe. They climb one rung of exposure at a time:

  torrent PATH   here: read the release from the files and make the torrent
  check TARGET   nebula, read-only: would the site take this release?
  seed TARGET    frost: copy the files there and seed them from transmission
  stage TARGET   nebula: upload the release, and with --at time its publish
  publish TARGET public: post to nyaa.si, then the site

  prepare PATH   all of the steps in order, up to --until (default: all)
  status TARGET  which steps are done
  list           what is staged on nebula
  cancel TARGET  unstage a release from nebula

TARGET is the release's path or its ID: the first 8 digits of the torrent's
infohash, shown by torrent and list.

torrent reads the project title from the name, the episode numbers and
versions from each file name, and the subtitle languages and episode
titles from the .mkv files. It keeps the torrent and what it read in
~/.cache/oc-release/ID, a cache that only saves hashing the files again.
Whether a release is seeded, staged or published is always asked of
frost and nebula themselves.

stage copies this script, the torrent and the release to
/srv/oldcastle/releases/ID on nebula and installs oc-release-ID.service,
which publishes it as svc-oldcastle with the credentials in
/srv/oldcastle/release.env, retrying every 15 minutes until it succeeds.
With --at it also installs oc-release-ID.timer, which survives reboots
and fires a release missed while nebula was down as soon as it is back;
staging again moves or, without --at, removes the timer.

publish starts that service and waits for it, then has frost announce
the torrent again, as nyaa's tracker turns it away until it is posted;
after a timed publish, run seed for that. What each site has
accepted is kept in state.json on nebula, so it never posts twice. --only
limits it to some of the sites and --dry-run prints what it would send.
Each site is a Publisher in this script; setting enabled = False on one
stops posting there (anidex.info, down since late 2026, is off).

--at takes "now", a weekday and time ("mon 18:00", the next one to come),
"HH:MM" (the next one to come) or "YYYY-MM-DD HH:MM", all Europe/Warsaw.
prepare defaults to the next Monday 18:00, the usual release slot, and
asks before anything public is set in motion.

Needs mkvtoolnix, rsync and ssh access to frost and nebula.
"""

import argparse
import base64
import io
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, ClassVar, cast
from zoneinfo import ZoneInfo

TZ = ZoneInfo("Europe/Warsaw")
DEFAULT_AT = "mon 18:00"
WEEKDAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
STEPS = ["torrent", "check", "seed", "stage", "publish"]

TRACKERS = [
    "http://anidex.moe:6969/announce",
    "http://nyaa.tracker.wf:7777/announce",
    "udp://tracker.uw0.xyz:6969",
]
MAX_PIECE_SIZE = 4 * 1024 * 1024

FROST = "frost"
FROST_DATA_DIR = "/volume1/data/oc/releases"
FROST_RPC_PORT = 9091
FROST_DOWNLOAD_DIR = "/data/oc/releases"  # FROST_DATA_DIR in the container
TRANSMISSION_LOCAL_ERROR = 3  # 1 and 2 are only tracker warnings

NEBULA = "nebula"
NEBULA_USER = "svc-oldcastle"
NEBULA_RELEASES_DIR = "/srv/oldcastle/releases"
NEBULA_ENV = "/srv/oldcastle/release.env"
NEBULA_APP_DIR = "/srv/oldcastle/app"
NEBULA_UV = "/usr/local/bin/uv"
UNIT_DIR = "/etc/systemd/system"

LANGUAGES = {"eng": "en", "pol": "pl", "rum": "ro", "dut": "nl"}


def cache_dir() -> Path:
    base = os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache"
    return Path(base) / "oc-release"


def run(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess:
    """Run a command; every step goes through here, so tests can fake it."""
    return subprocess.run(command, **kwargs)


def say(text: str = "") -> None:
    print(text, file=sys.stderr)


# --- reading the release from the files ---------------------------------


@dataclass
class ReleaseFile:
    file_name: str
    file_version: int
    episode_number: int | None
    episode_title: str | None
    languages: list[str]


@dataclass
class Release:
    name: str
    project: str
    is_batch: bool
    files: list[ReleaseFile]
    source: str = ""
    fingerprint: list[list[Any]] = field(default_factory=list)
    info_hash: str = ""
    magnet: str = ""

    @property
    def id(self) -> str:
        return self.info_hash[:8]

    @staticmethod
    def from_dict(data: dict[str, Any]) -> "Release":
        rest: dict[str, Any] = {k: v for k, v in data.items() if k != "files"}
        return Release(
            files=[ReleaseFile(**file) for file in data["files"]], **rest
        )

    def site_payload(self, release_date: str, links: list[str]) -> str:
        return json.dumps(
            {
                "project": self.project,
                "release_date": release_date,
                "links": [self.magnet, *links],
                "files": [asdict(file) for file in self.files],
            }
        )


def get_project_title(path: Path) -> str:
    title = path.stem if path.is_file() else path.name
    title = re.sub(r"\[[^\]]+\]", "", title).strip()
    title = re.sub(r"\s*- \d+(v\d+)?(-\d+)?$", "", title)
    return re.sub(r"\s+v\d+$", "", title).strip()


def get_version(name: str) -> int:
    """The version: "Title - 05v2 [CRC32]" or "Title v2 [CRC32]".

    Older releases had no "vN" and forced their CRC32 to XXXXVEEE instead,
    V the version and EEE the episode; a CRC32 that reads so is taken as
    one of them.
    """
    crc = re.search(r"\[([0-9a-f]{8})\]", name, flags=re.I)
    if not crc:
        raise ValueError(f"no [CRC32] in {name}")
    if match := re.search(r"(?<=[\d ])v(\d+) \[", name):
        return int(match.group(1))
    checksum = int(crc.group(1), 16)
    version = checksum >> 12 & 0xF
    if version and checksum & 0xFFF == (get_episode_number(name) or 0):
        return version
    return 1


def get_episode_number(name: str) -> int | None:
    match = re.search(r"(?<![v\d])(\d+)(v\d+)? \[[0-9a-f]{8}\]", name, re.I)
    return int(match.group(1)) if match else None


def get_media_paths(path: Path) -> list[Path]:
    if path.is_file():
        return [path]
    paths = sorted(p for p in path.iterdir() if p.suffix == ".mkv")
    if not paths:
        raise ValueError(f"no .mkv files in {path}")
    return paths


def get_fingerprint(path: Path) -> list[list[Any]]:
    """Name, size and mtime of every file, to tell when the data changed."""
    return [
        [p.name, p.stat().st_size, p.stat().st_mtime_ns]
        for p in get_media_paths(path)
    ]


def get_mkv_info(path: Path) -> Any:
    result = run(
        ["mkvmerge", "-J", str(path)],
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(result.stdout)


def get_subtitle_tracks(info: Any) -> list[tuple[int, str | None]]:
    """Return the subtitle tracks as (track ID, language), the language
    None for an untagged (und) track."""
    tracks: list[tuple[int, str | None]] = []
    for track in info["tracks"]:
        if track["type"] != "subtitles":
            continue
        code = track["properties"].get("language", "und")
        if code == "und":
            tracks.append((track["id"], None))
        elif code in LANGUAGES:
            tracks.append((track["id"], LANGUAGES[code]))
        else:
            raise ValueError(f"unknown subtitle language {code}")
    return tracks


def extract_text(ass_text: str) -> str:
    import ass_tag_parser

    return "".join(
        item.text
        for item in ass_tag_parser.parse_ass(ass_text)
        if isinstance(item, ass_tag_parser.AssText)
    ).replace("\\N", " ")


def find_episode_title(ass_text: str) -> str | None:
    import ass_parser

    titles: list[tuple[str, str]] = []
    for event in ass_parser.read_ass(ass_text).events:
        if event.actor == "[episode title]" or (
            event.actor == "[title]"
            and "series" not in event.style_name.lower()
        ):
            text = extract_text(event.text)
            title = re.sub(
                r"[–—]?\s*episode\s+#?\d+\s*[–—:]?\s*", "", text, flags=re.I
            )
            title = re.sub(r"^[-–—\s]+|[-–—\s]+$", "", title)
            titles.append((text, title))

    # prefer the line that also names the episode number
    titles.sort(key=lambda item: not re.search(r"\d|episode", item[0], re.I))
    return titles[0][1] if titles else None


def extract_subtitles(path: Path, track_id: int) -> str:
    return run(
        [
            "mkvextract",
            "tracks",
            "-r",
            "/dev/null",
            str(path),
            f"{track_id}:/dev/stdout",
        ],
        capture_output=True,
        text=True,
        check=True,
    ).stdout


def read_release(path: Path) -> Release:
    files = []
    for file_path in get_media_paths(path):
        tracks = get_subtitle_tracks(get_mkv_info(file_path))
        languages = list(
            dict.fromkeys(language for _, language in tracks if language)
        )
        title_track = next(
            (track for track in tracks if track[1] == "en"),
            tracks[0] if tracks else None,
        )
        files.append(
            ReleaseFile(
                file_name=file_path.name,
                file_version=get_version(file_path.name),
                episode_number=get_episode_number(file_path.name),
                episode_title=(
                    find_episode_title(
                        extract_subtitles(file_path, title_track[0])
                    )
                    if title_track
                    else None
                ),
                languages=languages,
            )
        )

    return Release(
        name=path.stem if path.is_file() else path.name,
        project=get_project_title(path),
        is_batch=path.is_dir(),
        files=files,
        source=str(path),
        fingerprint=get_fingerprint(path),
    )


# --- the workspace: a cache of the torrent and the release --------------


@dataclass
class Workspace:
    dir: Path

    @property
    def torrent_path(self) -> Path:
        return self.dir / "release.torrent"

    @property
    def release_path(self) -> Path:
        return self.dir / "release.json"

    def load(self) -> Release:
        return Release.from_dict(json.loads(self.release_path.read_text()))

    def save(self, release: Release) -> None:
        self.release_path.write_text(
            json.dumps(asdict(release), indent=2, ensure_ascii=False)
        )


def find_workspace(path: Path) -> Workspace | None:
    """The workspace of the files at path, if they haven't changed since."""
    if not cache_dir().exists():
        return None
    fingerprint = get_fingerprint(path)
    for directory in sorted(cache_dir().iterdir()):
        workspace = Workspace(directory)
        if not workspace.release_path.exists():
            continue
        release = workspace.load()
        if release.source == str(path) and release.fingerprint == fingerprint:
            return workspace
    return None


def resolve(target: str) -> Workspace:
    """Find the workspace of a release from its path or its ID."""
    if re.fullmatch(r"[0-9a-f]{8}", target):
        workspace = Workspace(cache_dir() / target)
        if workspace.release_path.exists():
            return workspace
    path = Path(target).resolve()
    if not path.exists():
        raise ValueError(f"no release with the path or ID {target}")
    workspace = find_workspace(path)
    if not workspace:
        raise ValueError(f"run `release torrent {target}` first")
    return workspace


# --- step: torrent --------------------------------------------------------


def build_torrent(path: Path, torrent_path: Path) -> Any:
    import torf

    torrent = torf.Torrent(path=path, trackers=TRACKERS)
    torrent.piece_size = min(torrent.piece_size, MAX_PIECE_SIZE)

    def callback(_torrent: Any, _path: str, done: int, total: int) -> None:
        print(f"\rhashing {done}/{total} pieces", end="", file=sys.stderr)

    torrent.generate(callback=callback, interval=1)
    say()
    torrent.write(torrent_path, overwrite=True)
    return torrent


def step_torrent(path: Path) -> Workspace:
    path = path.resolve()
    if workspace := find_workspace(path):
        say(f"torrent: already made, {workspace.dir}")
        return workspace

    release = read_release(path)
    cache_dir().mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=cache_dir()) as tmp:
        torrent_path = Path(tmp) / "release.torrent"
        torrent = build_torrent(path, torrent_path)
        release.info_hash = torrent.infohash
        release.magnet = str(torrent.magnet())
        workspace = Workspace(cache_dir() / release.id)
        workspace.dir.mkdir(exist_ok=True)
        torrent_path.replace(workspace.torrent_path)
    workspace.save(release)
    say(f"torrent: made {release.id}, {workspace.dir}")
    return workspace


def describe(release: Release) -> str:
    lines = [
        f"Release:  {release.name}{' (batch)' if release.is_batch else ''}",
        f"Project:  {release.project}",
        f"ID:       {release.id} ({release.info_hash})",
        "Files:",
    ]
    for file in release.files:
        number = file.episode_number
        lines.append(
            f"  v{file.file_version}"
            f" {number if number is not None else '-':>3}"
            f" [{','.join(file.languages)}]"
            f" {file.episode_title or '(no episode title)'}"
        )
        lines.append(f"      {file.file_name}")
    return "\n".join(lines)


# --- step: check ------------------------------------------------------------


def as_app_user(command: str) -> str:
    return f"sudo -u {NEBULA_USER} -H {command}"


def step_check(workspace: Workspace) -> str:
    release = workspace.load()
    result = run(
        [
            "ssh",
            NEBULA,
            as_app_user(
                f"{NEBULA_APP_DIR}/.venv/bin/python"
                f" {NEBULA_APP_DIR}/app/manage.py add_release --check -"
            ),
        ],
        input=release.site_payload(datetime.now(TZ).isoformat(), []),
        capture_output=True,
        text=True,
    )
    if result.returncode:
        raise RuntimeError(f"the site refuses the release: {result.stderr}")
    answer = result.stdout.strip()
    say(f"check: {answer}")
    return answer


# --- step: seed -------------------------------------------------------------


def ssh_hostname(host: str) -> str:
    result = run(
        ["ssh", "-G", host], capture_output=True, text=True, check=True
    )
    for line in result.stdout.splitlines():
        key, _, value = line.partition(" ")
        if key == "hostname":
            return value
    return host


class Transmission:
    def __init__(self, host: str, port: int) -> None:
        import requests

        self.url = f"http://{host}:{port}/transmission/rpc"
        self.session = requests.Session()

    def call(self, method: str, **arguments: Any) -> Any:
        for _ in range(2):
            response = self.session.post(
                self.url,
                json={"method": method, "arguments": arguments},
                timeout=60,
            )
            if response.status_code == 409:
                self.session.headers["X-Transmission-Session-Id"] = (
                    response.headers["X-Transmission-Session-Id"]
                )
                continue
            response.raise_for_status()
            result = response.json()
            if result["result"] != "success":
                raise RuntimeError(f"transmission: {result['result']}")
            return result["arguments"]
        raise RuntimeError("transmission: no session id")

    def get(self, info_hash: str) -> dict[str, Any] | None:
        torrents = self.call(
            "torrent-get",
            ids=[info_hash],
            fields=[
                "status",
                "percentDone",
                "recheckProgress",
                "error",
                "errorString",
            ],
        )["torrents"]
        return torrents[0] if torrents else None


def frost_transmission() -> Transmission:
    return Transmission(ssh_hostname(FROST), FROST_RPC_PORT)


def is_seeding(torrent: dict[str, Any] | None) -> bool:
    return bool(
        torrent
        and torrent["percentDone"] == 1
        and torrent["status"] not in {1, 2}  # waiting to verify, verifying
    )


def step_seed(
    workspace: Workspace,
    transmission: Transmission | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> None:
    release = workspace.load()
    transmission = transmission or frost_transmission()
    torrent = transmission.get(release.info_hash)
    if is_seeding(torrent):
        transmission.call("torrent-reannounce", ids=[release.info_hash])
        say("seed: frost is already seeding it, announced it again")
        return

    say(f"seed: copying {release.name} to {FROST}:{FROST_DATA_DIR}")
    run(
        [
            "rsync",
            "-a",
            "--partial",
            "--info=progress2",
            release.source,
            f"{FROST}:{FROST_DATA_DIR}/",
        ],
        check=True,
    )
    if torrent is None:
        transmission.call(
            "torrent-add",
            metainfo=base64.b64encode(
                workspace.torrent_path.read_bytes()
            ).decode(),
            **{"download-dir": FROST_DOWNLOAD_DIR, "paused": False},
        )
    else:
        transmission.call("torrent-verify", ids=[release.info_hash])
        sleep(2)

    while True:
        torrent = transmission.get(release.info_hash)
        if torrent is None:
            raise RuntimeError("transmission lost the torrent")
        if torrent["error"] == TRANSMISSION_LOCAL_ERROR:
            raise RuntimeError(f"transmission: {torrent['errorString']}")
        if is_seeding(torrent):
            say("\rseed: frost is seeding it" + " " * 10)
            return
        if torrent["status"] in {1, 2}:
            progress = torrent["recheckProgress"] * 100
            print(
                f"\rseed: frost verifying {progress:.0f}%",
                end="",
                file=sys.stderr,
            )
        elif torrent["status"] in {3, 4}:  # downloading: the data is off
            raise RuntimeError(
                "frost does not have all the data, "
                f"{torrent['percentDone'] * 100:.1f}% verified"
            )
        sleep(2)


# --- step: stage ------------------------------------------------------------


def parse_at(text: str, now: datetime) -> datetime | None:
    """When to publish; None for now."""
    text = text.strip().lower()
    if text == "now":
        return None

    if re.fullmatch(r"\d{4}-\d\d-\d\d \d\d?:\d\d", text):
        at = datetime.strptime(text, "%Y-%m-%d %H:%M").replace(tzinfo=TZ)
        if at <= now:
            raise ValueError(f"{text} is in the past")
        return at

    match = re.fullmatch(r"(?:([a-z]{3})[a-z]*\s+)?(\d\d?):(\d\d)", text)
    if not match:
        raise ValueError(f"can't read the time {text!r}")
    day, hour, minute = (
        match.group(1),
        int(match.group(2)),
        int(match.group(3)),
    )
    at = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if day is not None:
        if day not in WEEKDAYS:
            raise ValueError(f"unknown weekday {day!r}")
        at += timedelta((WEEKDAYS.index(day) - at.weekday()) % 7)
        if at <= now:
            at += timedelta(7)
    elif at <= now:
        at += timedelta(1)
    return at


def service_unit(release: Release) -> str:
    return f"""[Unit]
Description=Publish {release.name}
StartLimitIntervalSec=1d
StartLimitBurst=20

[Service]
Type=oneshot
User={NEBULA_USER}
WorkingDirectory={NEBULA_RELEASES_DIR}/{release.id}
EnvironmentFile={NEBULA_ENV}
ExecStart={NEBULA_UV} run --quiet --script release.py nebula-publish .
Restart=on-failure
RestartSec=15min
"""


def timer_unit(release: Release, at: datetime) -> str:
    return f"""[Unit]
Description=Publish {release.name} at {at:%Y-%m-%d %H:%M %Z}

[Timer]
OnCalendar={at:%Y-%m-%d %H:%M:%S} Europe/Warsaw
Persistent=true
AccuracySec=1s

[Install]
WantedBy=timers.target
"""


def stage_script(release: Release, staging: str, at: datetime | None) -> str:
    """The script, run as root on nebula, that stages an uploaded release."""
    unit = f"oc-release-{release.id}"
    target = f"{NEBULA_RELEASES_DIR}/{release.id}"
    if at:
        timer = f"""systemd-analyze calendar '{at:%Y-%m-%d %H:%M:%S} Europe/Warsaw' >/dev/null
install -m 644 {staging}/{unit}.timer {UNIT_DIR}/
systemctl daemon-reload
systemctl enable {unit}.timer
systemctl restart {unit}.timer"""
    else:
        timer = f"""systemctl disable --now {unit}.timer 2>/dev/null || true
rm -f {UNIT_DIR}/{unit}.timer
systemctl daemon-reload"""
    return f"""set -eu
install -d -o {NEBULA_USER} -g {NEBULA_USER} -m 750 {target}
install -o {NEBULA_USER} -g {NEBULA_USER} -m 640 \\
    {staging}/release.json {staging}/release.py {staging}/release.torrent \\
    {target}/
install -m 644 {staging}/{unit}.service {UNIT_DIR}/
{timer}
rm -rf {staging}
cd {target}
sudo -u {NEBULA_USER} -H {NEBULA_UV} sync --quiet --script release.py
"""


def ssh_root(script: str, **kwargs: Any) -> subprocess.CompletedProcess:
    return run(["ssh", NEBULA, f"sudo sh -c {shlex.quote(script)}"], **kwargs)


def step_stage(workspace: Workspace, at: datetime | None) -> None:
    release = workspace.load()
    staging = f"/tmp/oc-release-{release.id}"
    unit = f"oc-release-{release.id}"

    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        (tmp_path / "release.json").write_text(
            workspace.release_path.read_text()
        )
        (tmp_path / "release.py").write_bytes(Path(__file__).read_bytes())
        (tmp_path / "release.torrent").write_bytes(
            workspace.torrent_path.read_bytes()
        )
        (tmp_path / f"{unit}.service").write_text(service_unit(release))
        if at:
            (tmp_path / f"{unit}.timer").write_text(timer_unit(release, at))
        run(["ssh", NEBULA, f"rm -rf {staging}"], check=True)
        run(["scp", "-q", "-r", tmp, f"{NEBULA}:{staging}"], check=True)

    ssh_root(stage_script(release, staging, at), check=True)
    when = f"to publish {at:%a %Y-%m-%d %H:%M %Z}" if at else "without a time"
    say(f"stage: staged on {NEBULA} {when}")


# --- step: publish ----------------------------------------------------------


def announce_again(
    release: Release, transmission: Transmission | None = None
) -> None:
    """Have frost announce the release to its trackers now.

    nyaa's tracker refuses a torrent until it is posted there, and frost,
    which seeded it before, waits a long while before asking again.
    """
    try:
        transmission = transmission or frost_transmission()
        transmission.call("torrent-reannounce", ids=[release.info_hash])
    except (OSError, RuntimeError) as ex:
        say(
            f"publish: frost did not announce it again ({ex}); "
            f"`release seed {release.id}` does that"
        )


def step_publish(
    workspace: Workspace,
    only: list[str],
    dry_run: bool,
    transmission: Transmission | None = None,
) -> None:
    release = workspace.load()
    arguments = [*(f"--only={site}" for site in only)]
    if dry_run:
        arguments.append("--dry-run")
    if not only and not dry_run:
        # the service does it all, and retries if a site is down
        command = f"systemctl start oc-release-{release.id}.service"
    else:
        command = shlex.join(
            [
                "systemd-run",
                "--wait",
                "--pipe",
                "--quiet",
                f"--uid={NEBULA_USER}",
                f"--property=EnvironmentFile={NEBULA_ENV}",
                f"--working-directory={NEBULA_RELEASES_DIR}/{release.id}",
                NEBULA_UV,
                "run",
                "--quiet",
                "--script",
                "release.py",
                "nebula-publish",
                ".",
                *arguments,
            ]
        )
    result = ssh_root(
        f"test -d {NEBULA_RELEASES_DIR}/{release.id} || "
        f"{{ echo 'not staged; run `release stage` first' >&2; exit 3; }}\n"
        f"{command}"
    )
    if result.returncode:
        raise RuntimeError(
            f"publish failed; `release status {release.id}` shows what is "
            "left, and the service retries every 15 minutes"
        )
    if dry_run:
        say("publish: dry run done")
        return
    announce_again(release, transmission)
    say("publish: done")


# --- nebula, as svc-oldcastle -------------------------------------------


class Publisher:
    """A place publish posts a release to.

    Subclasses register themselves and run in the order they are defined
    here, so the site, which links to the others, comes last. Set enabled
    = False on one to stop posting there.
    """

    registry: ClassVar[list[type["Publisher"]]] = []
    name: ClassVar[str]
    enabled: ClassVar[bool] = True

    def __init_subclass__(cls, **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)
        Publisher.registry.append(cls)

    def publish(
        self,
        release: Release,
        torrent_path: Path,
        state: dict[str, Any],
        dry_run: bool,
    ) -> str:
        """Post the release; return its URL there, or "" if it has none."""
        raise NotImplementedError


class Nyaa(Publisher):
    name = "nyaa.si"
    url = "https://nyaa.si/api/upload"
    category = "1_2"  # anime, English-translated
    information = "https://oldcastle.moe"

    def publish(
        self,
        release: Release,
        torrent_path: Path,
        state: dict[str, Any],
        dry_run: bool,
    ) -> str:
        data = {
            "torrent_data": json.dumps(
                {
                    "name": release.name,
                    "category": self.category,
                    "information": self.information,
                    "description": "",
                    "anonymous": False,
                    "hidden": False,
                    "complete": release.is_batch,
                    "remake": False,
                    "trusted": True,
                }
            )
        }
        if dry_run:
            print(f"{self.name}: would post {data}")
            return ""

        import requests

        with torrent_path.open("rb") as handle:
            response = requests.post(
                self.url,
                auth=(os.environ["NYAA_SI_USER"], os.environ["NYAA_SI_PASS"]),
                data=data,
                files={"torrent": (f"{release.name}.torrent", handle)},
                timeout=120,
            )
        response.raise_for_status()
        result = response.json()
        if result.get("errors"):
            raise RuntimeError(f"{self.name}: {result['errors']}")
        return result["url"]


class Anidex(Publisher):
    name = "anidex.info"
    enabled = False  # down since late 2026: its DNS points at 127.0.0.1
    url = "https://anidex.info/api/"
    category = 1  # anime, subbed
    language = 1  # English

    def publish(
        self,
        release: Release,
        torrent_path: Path,
        state: dict[str, Any],
        dry_run: bool,
    ) -> str:
        data: dict[str, Any] = {
            "subcat_id": self.category,
            "lang_id": self.language,
            "tt_api": 1,
            "private": 0,
        }
        if dry_run:
            print(f"{self.name}: would post {data} and the group's key")
            return ""

        import requests

        data["api_key"] = os.environ["ANIDEX_API_KEY"]
        data["group_id"] = os.environ["ANIDEX_GROUP_ID"]
        with torrent_path.open("rb") as handle:
            response = requests.post(
                self.url,
                data=data,
                files={"file": (f"{release.name}.torrent", handle)},
                timeout=120,
            )
        response.raise_for_status()
        if not response.text.startswith("https://"):
            raise RuntimeError(f"{self.name}: {response.text}")
        return response.text.strip()


class Site(Publisher):
    name = "oldcastle.moe"

    def publish(
        self,
        release: Release,
        torrent_path: Path,
        state: dict[str, Any],
        dry_run: bool,
    ) -> str:
        # add_release is idempotent, so this runs on every attempt and
        # picks up links posted since
        command = [
            f"{NEBULA_APP_DIR}/.venv/bin/python",
            f"{NEBULA_APP_DIR}/app/manage.py",
            "add_release",
            "-",
        ]
        if dry_run:
            command.append("--check")
        payload = release.site_payload(
            state["release_date"], list(state["links"].values())
        )
        run(command, input=payload, text=True, check=True)
        return ""


def publishers() -> list[Publisher]:
    return [cls() for cls in Publisher.registry if cls.enabled]


def nebula_publish(directory: Path, only: list[str], dry_run: bool) -> None:
    release = Release.from_dict(
        json.loads((directory / "release.json").read_text())
    )
    # keep our lines in order with those of add_release in the journal
    cast(io.TextIOWrapper, sys.stdout).reconfigure(line_buffering=True)
    torrent_path = directory / "release.torrent"
    state_path = directory / "state.json"
    state = json.loads(state_path.read_text()) if state_path.exists() else {}

    def save() -> None:
        if not dry_run:
            state_path.write_text(json.dumps(state, indent=2))

    # fixed on the first attempt, so that retries update the same release
    state.setdefault("release_date", datetime.now(TZ).isoformat())
    links: dict[str, str] = state.setdefault("links", {})
    save()

    failed = []
    for publisher in publishers():
        name = publisher.name
        if only and name not in only:
            continue
        if name in links:
            print(f"{name}: already posted, {links[name]}")
            continue
        try:
            url = publisher.publish(release, torrent_path, state, dry_run)
        except Exception as ex:
            print(f"{name}: {ex}", file=sys.stderr)
            failed.append(name)
            continue
        if url:
            links[name] = url
            print(f"{name}: {url}")
            save()

    if failed:
        sys.exit(f"failed: {', '.join(failed)}")


# --- status, list, cancel -------------------------------------------------


def status_script(release_id: str) -> str:
    unit = f"oc-release-{release_id}"
    target = f"{NEBULA_RELEASES_DIR}/{release_id}"
    return f"""
if [ -d {target} ]; then echo staged=yes; else echo staged=no; fi
echo timer=$(systemctl show -P NextElapseUSecRealtime {unit}.timer 2>/dev/null)
echo service=$(systemctl show -P ActiveState {unit}.service 2>/dev/null)/$(systemctl show -P Result {unit}.service 2>/dev/null)
echo state=$(cat {target}/state.json 2>/dev/null | tr -d '\\n')
"""


def step_status(
    workspace: Workspace, transmission: Transmission | None = None
) -> dict[str, Any]:
    release = workspace.load()
    status: dict[str, Any] = {"torrent": str(workspace.dir)}
    try:
        torrent = (transmission or frost_transmission()).get(release.info_hash)
        status["seeded"] = is_seeding(torrent)
    except Exception as ex:
        status["seeded"] = f"unknown ({ex})"

    result = ssh_root(
        status_script(release.id), capture_output=True, text=True
    )
    remote = dict(
        line.split("=", 1)
        for line in result.stdout.splitlines()
        if "=" in line
    )
    status["staged"] = remote.get("staged") == "yes"
    status["timer"] = remote.get("timer") or None
    status["service"] = remote.get("service")
    state = json.loads(remote["state"]) if remote.get("state") else {}
    status["published"] = state.get("links", {})
    status["release_date"] = state.get("release_date")

    print(describe(release))
    print()
    for key, value in status.items():
        print(f"{key + ':':14} {value}")
    return status


def list_releases() -> None:
    ssh_root(
        f"""
systemctl list-timers --all --no-pager 'oc-release-*'
echo
for dir in {NEBULA_RELEASES_DIR}/*/; do
    [ -d "$dir" ] || continue
    id=$(basename "$dir")
    name=$(sed -n 's/^  "name": "\\(.*\\)",$/\\1/p' "$dir/release.json")
    state=$(systemctl show -P ActiveState "oc-release-$id.service")
    result=$(systemctl show -P Result "oc-release-$id.service")
    posted=$(grep -c '"https://' "$dir/state.json" 2>/dev/null || true)
    echo "$id  $name  service $state/$result, posted to ${{posted:-0}}"
done
""",
        check=True,
    )


def cancel_script(release_id: str) -> str:
    if not re.fullmatch(r"[0-9a-f]{8}", release_id):
        raise ValueError(f"not a release ID: {release_id}")
    unit = f"oc-release-{release_id}"
    return f"""set -eu
systemctl disable --now {unit}.timer 2>/dev/null || true
systemctl stop {unit}.service 2>/dev/null || true
rm -f {UNIT_DIR}/{unit}.timer {UNIT_DIR}/{unit}.service
systemctl daemon-reload
rm -rf {NEBULA_RELEASES_DIR}/{release_id}
echo "unstaged {release_id}"
"""


def cancel(target: str) -> None:
    release_id = (
        target
        if re.fullmatch(r"[0-9a-f]{8}", target)
        else resolve(target).dir.name
    )
    ssh_root(cancel_script(release_id), check=True)


# --- prepare: all of it ---------------------------------------------------


def confirm(question: str, yes: bool) -> bool:
    if yes:
        return True
    if not sys.stdin.isatty():
        raise RuntimeError(f"{question} Not asked without a terminal; pass -y")
    return input(f"{question} [y/N] ").strip().lower() == "y"


def prepare(
    path: Path,
    at: datetime | None,
    until: str,
    yes: bool,
) -> None:
    last = STEPS.index(until)
    workspace = step_torrent(path)
    release = workspace.load()
    say()
    say(describe(release))
    say()

    if last >= STEPS.index("check"):
        step_check(workspace)
    if last >= STEPS.index("seed"):
        step_seed(workspace)
    if last >= STEPS.index("stage"):
        public = last >= STEPS.index("publish")
        when = f"{at:%a %Y-%m-%d %H:%M %Z}" if at else "right away"
        if public and not confirm(f"Publish {release.name} {when}?", yes):
            say("Stopped before staging; nothing public is set up.")
            return
        step_stage(workspace, at if public else None)
        if public and at is None:
            step_publish(workspace, only=[], dry_run=False)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    subparsers = parser.add_subparsers(dest="mode", required=True)

    def add(name: str, help: str) -> argparse.ArgumentParser:
        return subparsers.add_parser(name, help=help)

    torrent = add("torrent", "read the release and make the torrent")
    torrent.add_argument("path", type=Path, help="the .mkv or batch dir")

    for name, help in [
        ("check", "ask the site whether it would take the release"),
        ("seed", "seed the release from frost"),
        ("status", "show which steps are done"),
        ("cancel", "unstage the release from nebula"),
    ]:
        add(name, help).add_argument("target", help="the path or the ID")

    stage = add("stage", "upload the release to nebula")
    stage.add_argument("target", help="the path or the ID")
    stage.add_argument(
        "--at", help="also time its publish (see above); without it, untimed"
    )
    stage.add_argument(
        "-y", "--yes", action="store_true", help="don't ask before timing it"
    )

    publish = add("publish", "post the release now")
    publish.add_argument("target", help="the path or the ID")
    publish.add_argument(
        "--only",
        action="append",
        choices=[publisher.name for publisher in publishers()],
        default=[],
        help="post only to this site; can be repeated",
    )
    publish.add_argument(
        "-n", "--dry-run", action="store_true", help="print, don't post"
    )
    publish.add_argument(
        "-y", "--yes", action="store_true", help="don't ask before posting"
    )

    prepare_parser = add("prepare", "run the steps in order")
    prepare_parser.add_argument(
        "path", type=Path, help="the .mkv or batch dir"
    )
    prepare_parser.add_argument(
        "--at",
        default=DEFAULT_AT,
        help=f'when to publish, Europe/Warsaw (default: "{DEFAULT_AT}")',
    )
    prepare_parser.add_argument(
        "--until",
        choices=STEPS,
        default="publish",
        help="the last step to run (default: publish, that is all)",
    )
    prepare_parser.add_argument(
        "-y", "--yes", action="store_true", help="don't ask before publishing"
    )

    add("list", "show what is staged on nebula")

    nebula = subparsers.add_parser("nebula-publish")  # what nebula runs
    nebula.add_argument("dir", type=Path)
    nebula.add_argument("--only", action="append", default=[])
    nebula.add_argument("--dry-run", action="store_true")

    return parser.parse_args()


def main() -> None:
    try:
        run_mode(parse_args())
    except KeyboardInterrupt:
        sys.exit("release: interrupted")
    except subprocess.CalledProcessError as ex:
        sys.exit(f"release: {shlex.join(map(str, ex.cmd))} failed")
    except (RuntimeError, ValueError, OSError) as ex:
        sys.exit(f"release: {ex}")


def run_mode(args: argparse.Namespace) -> None:
    now = datetime.now(TZ)
    match args.mode:
        case "torrent":
            print(describe(step_torrent(args.path).load()))
        case "check":
            step_check(resolve(args.target))
        case "seed":
            step_seed(resolve(args.target))
        case "stage":
            workspace = resolve(args.target)
            at = parse_at(args.at, now) if args.at else None
            if args.at and at is None:
                raise ValueError("stage --at now: use `release publish`")
            name = workspace.load().name
            if at and not confirm(f"Publish {name} at {at:%c}?", args.yes):
                return
            step_stage(workspace, at)
        case "publish":
            workspace = resolve(args.target)
            name = workspace.load().name
            if args.dry_run or confirm(f"Publish {name} now?", args.yes):
                step_publish(workspace, args.only, args.dry_run)
        case "prepare":
            prepare(args.path, parse_at(args.at, now), args.until, args.yes)
        case "status":
            step_status(resolve(args.target))
        case "list":
            list_releases()
        case "cancel":
            cancel(args.target)
        case "nebula-publish":
            nebula_publish(args.dir, args.only, args.dry_run)


if __name__ == "__main__":
    main()
