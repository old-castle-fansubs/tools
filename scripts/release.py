# /// script
# requires-python = ">=3.13"
# dependencies = [
#     "ass-parser==1.0",
#     "ass-tag-parser==2.5.0",
#     "requests==2.34.2",
#     "torf==4.3.1",
# ]
#
# [tool.uv]
# exclude-newer = "2026-11-25T00:00:00Z"
# # our own package, released after the cutoff and without dependencies
# exclude-newer-package = { ass-tag-parser = "2026-12-24T00:00:00Z" }
# ///
"""Release a file or a batch directory on nyaa.si and the site.

    release prepare mako 05 --at "mon 18:00"
    release prepare mako batch --at "mon 18:00"

A release goes out in steps. Each step can be run on its own, checks what
is already done and does only the rest, so running one again is always
safe. They climb one rung of exposure at a time:

  torrent PATH   here: read the release from the files and make the torrent
  check TARGET   nebula, read-only: would the site take this release?
  seed TARGET    frost: copy the files there and seed them from transmission
  upload TARGET  nebula: hand the release and its torrent to the site, dated
                 --at; from then on the site has it, out of sight until then

  prepare PATH   all of the steps in order, up to --until (default: all);
  prepare SLUG EPISODE|batch   the same for an episode of the show in
                 ~/oc/releases/SLUG, or the show's one batch directory
  status TARGET  whether frost seeds it and what the site would do with it

Releases live in ~/oc/releases/SLUG/ ($OC_RELEASES), the slug the site and
the subs use; that directory is frost's, and frost seeds each release from
where it lies there. TARGET is the release's path or its ID: the first 8 digits of the torrent's
infohash, shown by torrent.

torrent reads the project title from the name, the episode numbers and
versions from each file name, and the subtitle languages and episode
titles from the .mkv files. It keeps the torrent and what it read in
~/.cache/oc-release/ID, a cache that only saves hashing the files again.

The site keeps the time. It shows an uploaded release from its date on,
and at that time nebula's oldcastle-publish.timer posts the torrent to
nyaa.si, so nothing here has to run then; frost's reannounce poller then
gets nyaa.si's tracker to take the torrent. A release is moved or called
off by its date in the site's admin, or by deleting it there before then.

--at takes "now", a weekday and time ("mon 18:00", the next one to come),
"HH:MM" (the next one to come) or "YYYY-MM-DD HH:MM", all Europe/Warsaw;
what it settles on is shown in UTC too, the time the site's admin shows.
prepare defaults to the next Monday 18:00, the usual release slot, and
asks before anything public is set in motion.

Needs mkvtoolnix, rsync and ssh access to frost and nebula.
"""

import argparse
import base64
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
from pathlib import Path, PurePosixPath
from typing import Any
from zoneinfo import ZoneInfo

TZ = ZoneInfo("Europe/Warsaw")
DEFAULT_AT = "mon 18:00"
WEEKDAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
STEPS = ["torrent", "check", "seed", "upload"]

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
NEBULA_APP_DIR = "/srv/oldcastle/app"

LANGUAGES = {"eng": "en", "pol": "pl", "rum": "ro", "dut": "nl", "jpn": "ja"}


def releases_dir() -> Path:
    """Where the releases live, a directory per show's slug."""
    return Path(os.environ.get("OC_RELEASES") or Path.home() / "oc/releases")


def find_release(slug: str, which: str) -> Path:
    """The release of a show's episode, or with "batch" its batch directory."""
    show = releases_dir() / slug
    if not show.is_dir():
        shows = sorted(d.name for d in releases_dir().iterdir() if d.is_dir())
        raise ValueError(f"no {show}; the shows are {', '.join(shows)}")
    if which == "batch":
        found = sorted(d for d in show.iterdir() if d.is_dir())
        what = "batch directory"
    elif which.isdigit():
        pattern = re.compile(
            rf" - 0*{int(which)}(v\d+)? \[[0-9A-F]{{8}}\]\.mkv"
        )
        found = sorted(
            f for f in show.rglob("*.mkv") if pattern.search(f.name)
        )
        what = f"episode {which}"
    else:
        raise ValueError(f'"{which}" is neither an episode number nor "batch"')
    if len(found) != 1:
        names = "".join(f"\n  {f}" for f in found)
        raise ValueError(f"{len(found)} of {what} in {show}{names}")
    return found[0]


def frost_place(source: str) -> PurePosixPath:
    """The directory a release lies in, under releases_dir() and frost's."""
    path = Path(source).resolve()
    try:
        relative = path.relative_to(releases_dir().resolve())
    except ValueError:
        raise ValueError(
            f"{path} is not in {releases_dir()}/SLUG/; move it there first"
        ) from None
    if len(relative.parts) < 2:
        raise ValueError(f"{path} is not in a show's {releases_dir()}/SLUG/")
    return PurePosixPath(*relative.parent.parts)


def cache_dir() -> Path:
    base = os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache"
    return Path(base) / "oc-release"


def run(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess:
    """Run a command; every step goes through here, so tests can fake it."""
    return subprocess.run(command, **kwargs)


def say(text: str = "") -> None:
    print(text, file=sys.stderr)


STEP_TITLES = {
    "torrent": "read the files and make the torrent (here)",
    "check": "ask the site whether it would take it (nebula, changes nothing)",
    "seed": "seed it from frost",
    "upload": "hand it to the site, dated (it is set in motion from here)",
}
# the step prepare is in, whose lines go under its heading; None alone
heading: str | None = None


def bar(fraction: float, width: int = 24) -> str:
    """A progress bar with its percentage."""
    fraction = min(max(fraction, 0.0), 1.0)
    filled = round(fraction * width)
    return f"[{'#' * filled}{'.' * (width - filled)}] {fraction * 100:3.0f}%"


def report(step: str, text: str, progress: bool = False) -> None:
    """A step's line: under prepare's heading for it, else "step: text".
    A progress line is redrawn in place until the next line."""
    prefix = "      " if heading == step else f"{step}: "
    line = f"\r{prefix}{text}"
    print(
        line if progress else line + "\033[K",
        end="" if progress else "\n",
        file=sys.stderr,
    )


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

    def site_payload(
        self, release_date: str, torrent: bytes | None = None
    ) -> str:
        payload: dict[str, Any] = {
            "project": self.project,
            "release_date": release_date,
            "links": [self.magnet],
            "files": [asdict(file) for file in self.files],
        }
        if torrent is not None:
            payload["torrent"] = base64.b64encode(torrent).decode()
        return json.dumps(payload)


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

    try:
        text = "".join(
            item.text
            for item in ass_tag_parser.parse_ass(ass_text)
            if isinstance(item, ass_tag_parser.AssText)
        )
    except ass_tag_parser.ParseError:
        # libass takes what the parser refuses, such as a \t that started
        # before its line, as baked effects write it; the text is the same
        text = re.sub(r"{[^}]*}", "", ass_text)
    return text.replace("\\N", " ")


def is_drawing(ass_text: str) -> bool:
    """Whether a line draws shapes (\\p1 and up) instead of writing text."""
    return bool(re.search(r"\\p[1-9]", ass_text))


def find_episode_title(ass_text: str) -> str | None:
    import ass_parser

    titles: list[tuple[str, str]] = []
    for event in ass_parser.read_ass(ass_text).events:
        if is_drawing(event.text):
            continue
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


def subs_dir() -> Path:
    """Where the subtitles live, a directory per show's slug."""
    return Path(os.environ.get("OC_SUBS") or Path.home() / "oc/subs")


def find_bsub(file_path: Path, number: int | None) -> Path | None:
    """The .bsub an episode was muxed from: subs/SLUG/NN.bsub, the slug
    being the show's directory in releases_dir()."""
    if number is None:
        return None
    try:
        relative = file_path.resolve().relative_to(releases_dir().resolve())
    except ValueError:
        return None
    show = subs_dir() / relative.parts[0]
    for name in [f"{number:02d}", f"{number:03d}", str(number)]:
        if (show / f"{name}.bsub").exists():
            return show / f"{name}.bsub"
    return None


def bsub_episode_title(text: str) -> str | None:
    """The English text of a .bsub's first [episode title] line, the Polish
    if it has none. The .mkv may have it only drawn in shapes."""
    blocks = re.split(r"\n\s*\n", text)
    for block in blocks:
        lines = block.strip().splitlines()
        if not lines or not lines[0].rstrip().endswith("| [episode title]"):
            continue
        texts: dict[str, str] = {}
        for line in lines[1:]:
            if match := re.match(r"\s+(\w+): (.*)", line):
                texts[match[1]] = match[2]
        for language in ["en", "pl"]:
            if title := extract_text(texts.get(language, "")).strip():
                return title
    return None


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
        number = get_episode_number(file_path.name)
        bsub = find_bsub(file_path, number)
        if bsub:
            episode_title = bsub_episode_title(bsub.read_text())
        elif title_track:
            episode_title = find_episode_title(
                extract_subtitles(file_path, title_track[0])
            )
        else:
            episode_title = None
        files.append(
            ReleaseFile(
                file_name=file_path.name,
                file_version=get_version(file_path.name),
                episode_number=number,
                episode_title=episode_title,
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
        report("torrent", f"hashing {bar(done / total)}", progress=True)

    torrent.generate(callback=callback, interval=1)
    torrent.write(torrent_path, overwrite=True)
    return torrent


def step_torrent(path: Path) -> Workspace:
    path = path.resolve()
    if workspace := find_workspace(path):
        report("torrent", f"\u2713 already made, {workspace.dir}")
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
    report("torrent", f"\u2713 made {release.id}, {workspace.dir}")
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


def add_release(payload: str, check: bool) -> str:
    """Run the site's add_release on nebula; return what it says."""
    command = (
        f"{NEBULA_APP_DIR}/.venv/bin/python"
        f" {NEBULA_APP_DIR}/app/manage.py add_release {'--check ' if check else ''}-"
    )
    result = run(
        ["ssh", NEBULA, as_app_user(command)],
        input=payload,
        capture_output=True,
        text=True,
    )
    if result.returncode:
        error = result.stderr.strip()
        if "already has this torrent" in error:
            error += (
                "\nTo move a release, change its date in the site's admin;"
                " to call it off, delete it there."
            )
        raise RuntimeError(f"the site refuses the release: {error}")
    return result.stdout.strip()


def step_check(workspace: Workspace) -> str:
    release = workspace.load()
    answer = add_release(
        release.site_payload(datetime.now(TZ).isoformat()), check=True
    )
    report("check", f"\u2713 {answer}")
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
        report(
            "seed", "\u2713 frost is already seeding it, announced it again"
        )
        return

    place = frost_place(release.source)
    report(
        "seed", f"copying {release.name} to {FROST}:{FROST_DATA_DIR}/{place}"
    )
    # releases_dir() is frost's own, so this usually finds nothing to copy
    run(
        [
            "rsync",
            "-a",
            "--protect-args",  # the remote path has spaces and brackets
            "--partial",
            "--info=progress2",
            release.source,
            f"{FROST}:{FROST_DATA_DIR}/{place}/",
        ],
        check=True,
    )
    if torrent is None:
        transmission.call(
            "torrent-add",
            metainfo=base64.b64encode(
                workspace.torrent_path.read_bytes()
            ).decode(),
            **{
                "download-dir": f"{FROST_DOWNLOAD_DIR}/{place}",
                "paused": False,
            },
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
            report(
                "seed",
                f"\u2713 frost is seeding it from {FROST_DOWNLOAD_DIR}/{place}",
            )
            return
        if torrent["status"] in {1, 2}:
            progress = torrent["recheckProgress"] * 100
            report(
                "seed", f"frost verifying {bar(progress / 100)}", progress=True
            )
        elif torrent["status"] in {3, 4}:  # downloading: the data is off
            raise RuntimeError(
                "frost does not have all the data, "
                f"{torrent['percentDone'] * 100:.1f}% verified"
            )
        sleep(2)


# --- step: upload -----------------------------------------------------------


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


def describe_at(at: datetime | None) -> str:
    """When, as here and as the site's admin shows it."""
    if at is None:
        return "now"
    utc = at.astimezone(ZoneInfo("UTC"))
    return f"{at:%a %Y-%m-%d %H:%M %Z} ({utc:%H:%M} UTC)"


def step_upload(
    workspace: Workspace, at: datetime | None, now: datetime | None = None
) -> str:
    """Hand the release, its torrent and its date to the site."""
    release = workspace.load()
    release_date = at or now or datetime.now(TZ)
    answer = add_release(
        release.site_payload(
            release_date.isoformat(), workspace.torrent_path.read_bytes()
        ),
        check=False,
    )
    report("upload", f"\u2713 {answer}, out {describe_at(at)}")
    return answer


# --- status -------------------------------------------------------------------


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
    try:
        status["site"] = add_release(
            release.site_payload(datetime.now(TZ).isoformat()), check=True
        )
    except RuntimeError as ex:
        status["site"] = str(ex)

    print(describe(release))
    print()
    for key, value in status.items():
        print(f"{key + ':':10} {value}")
    return status


# --- prepare: all of it ---------------------------------------------------


def confirm(question: str, yes: bool) -> bool:
    if yes:
        return True
    if not sys.stdin.isatty():
        raise RuntimeError(f"{question} Not asked without a terminal; pass -y")
    return input(f"{question} [y/N] ").strip().lower() == "y"


def begin(step: str, until: str) -> None:
    """Print the heading of one of prepare's steps."""
    global heading
    heading = step
    number, total = STEPS.index(step) + 1, STEPS.index(until) + 1
    say()
    say(f"[{number}/{total}] {step:8}{STEP_TITLES[step]}")


def prepare(
    path: Path,
    at: datetime | None,
    until: str,
    yes: bool,
) -> None:
    global heading
    last = STEPS.index(until)
    say(f"Releasing {path.name}, out {describe_at(at)}")
    if until != "upload":
        say(f"Stopping after {until}; nothing public is set up.")
    try:
        begin("torrent", until)
        workspace = step_torrent(path)
        release = workspace.load()
        say()
        for line in describe(release).splitlines():
            say(f"      {line}")

        if last >= STEPS.index("check"):
            begin("check", until)
            step_check(workspace)
        if last >= STEPS.index("seed"):
            begin("seed", until)
            step_seed(workspace)
        if last >= STEPS.index("upload"):
            begin("upload", until)
            question = f"      Release {release.name} {describe_at(at)}?"
            if not confirm(question, yes):
                say()
                say("Stopped before the upload; nothing public is set up.")
                return
            step_upload(workspace, at)
    finally:
        heading = None
    say()
    if last == STEPS.index("upload"):
        when = "now" if at is None else f"on {describe_at(at)}"
        say(f"Done. The site shows it and posts it to nyaa.si {when}.")
        say("Frost seeds it, and nothing here has to run then.")
    else:
        say(f"Done up to {until}; nothing public is set up.")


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
        ("status", "show what frost and the site have of it"),
    ]:
        add(name, help).add_argument("target", help="the path or the ID")

    upload = add("upload", "hand the release to the site, dated --at")
    upload.add_argument("target", help="the path or the ID")
    upload.add_argument(
        "--at",
        default=DEFAULT_AT,
        help=f'when it comes out, Europe/Warsaw (default: "{DEFAULT_AT}")',
    )
    upload.add_argument(
        "-y", "--yes", action="store_true", help="don't ask before uploading"
    )

    prepare_parser = add("prepare", "run the steps in order")
    prepare_parser.add_argument(
        "release", help="the .mkv or batch dir, or the show's SLUG"
    )
    prepare_parser.add_argument(
        "episode",
        nargs="?",
        help='after a SLUG: the episode number, or "batch"',
    )
    prepare_parser.add_argument(
        "--at",
        default=DEFAULT_AT,
        help=f'when it comes out, Europe/Warsaw (default: "{DEFAULT_AT}")',
    )
    prepare_parser.add_argument(
        "--until",
        choices=STEPS,
        default="upload",
        help="the last step to run (default: upload, that is all)",
    )
    prepare_parser.add_argument(
        "-y", "--yes", action="store_true", help="don't ask before uploading"
    )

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
        case "upload":
            workspace = resolve(args.target)
            at = parse_at(args.at, now)
            name = workspace.load().name
            if confirm(f"Release {name} {describe_at(at)}?", args.yes):
                step_upload(workspace, at, now)
        case "prepare":
            path = (
                find_release(args.release, args.episode)
                if args.episode
                else Path(args.release)
            )
            prepare(path, parse_at(args.at, now), args.until, args.yes)
        case "status":
            step_status(resolve(args.target))


if __name__ == "__main__":
    main()
