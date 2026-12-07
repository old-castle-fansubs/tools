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
"""Release a file or a batch directory on nyaa.si, anidex.info and the site.

    release "[OldCastle] Title - 05 [ABCD1005].mkv" --at "mon 18:00"

  prepare PATH   run here: make the torrent, seed it on frost, and queue
                 the publish on nebula for --at
  list           show the queued and finished releases on nebula
  cancel ID      drop a queued release from nebula
  publish DIR    what nebula runs at the queued time; not for you

prepare builds the torrent, rsyncs PATH to frost:/volume1/data/torrents
and adds it to frost's transmission, waiting until it has verified the
data and is seeding. It reads the release from the files (the project
title from the name, episode numbers and versions from each file name,
subtitle languages and episode titles from the .mkv), checks it against
the site on nebula, and shows all of it before asking to go ahead.

Then it copies itself, the torrent and the release to
/srv/oldcastle/releases/ID on nebula and installs a systemd timer
oc-release-ID that runs `publish` as svc-oldcastle at --at, with the
credentials in /srv/oldcastle/release.env (NYAA_SI_USER, NYAA_SI_PASS,
ANIDEX_API_KEY, ANIDEX_GROUP_ID). The timer survives reboots, and a release
missed while nebula was down goes out as soon as it is back.

publish posts the torrent to nyaa.si and anidex.info and adds the release
with all its links to the site (manage.py add_release). Whatever succeeded
is remembered in state.json, and a failed publish is retried every 15
minutes, so a retry only does what is left.

--at takes "now", a weekday and time ("mon 18:00", the next one to come),
"HH:MM" (the next one to come) or "YYYY-MM-DD HH:MM", all Europe/Warsaw.
It defaults to the next Monday 18:00, the usual release slot.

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
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

TZ = ZoneInfo("Europe/Warsaw")
DEFAULT_AT = "mon 18:00"
WEEKDAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]

TRACKERS = [
    "http://anidex.moe:6969/announce",
    "http://nyaa.tracker.wf:7777/announce",
    "udp://tracker.uw0.xyz:6969",
]
MAX_PIECE_SIZE = 4 * 1024 * 1024

FROST = "frost"
FROST_DATA_DIR = "/volume1/data/torrents"
FROST_RPC_PORT = 9091
FROST_DOWNLOAD_DIR = "/data/torrents"  # FROST_DATA_DIR inside the container

NEBULA = "nebula"
NEBULA_USER = "svc-oldcastle"
NEBULA_RELEASES_DIR = "/srv/oldcastle/releases"
NEBULA_ENV = "/srv/oldcastle/release.env"
NEBULA_APP_DIR = "/srv/oldcastle/app"
NEBULA_UV = "/usr/local/bin/uv"
UNIT_DIR = "/etc/systemd/system"

NYAA_URL = "https://nyaa.si/api/upload"
NYAA_CATEGORY = "1_2"  # anime, English-translated
NYAA_INFO = "https://oldcastle.moe"
ANIDEX_URL = "https://anidex.info/api/"
ANIDEX_CATEGORY = 1  # anime, subbed
ANIDEX_LANGUAGE = 1  # English

LANGUAGES = {"eng": "en", "pol": "pl", "rum": "ro", "dut": "nl"}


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
    magnet: str = ""


def get_project_title(path: Path) -> str:
    title = path.stem if path.is_file() else path.name
    title = re.sub(r"\[[^\]]+\]", "", title).strip()
    return re.sub(r"\s*- \d+(-\d+)?$", "", title).strip()


def get_version(name: str) -> int:
    match = re.search(r"\[[0-9a-f]{4}([0-9a-f])[0-9a-f]{3}\]", name, re.I)
    if not match:
        raise ValueError(f"no [CRC32] with a version in {name}")
    return int(match.group(1), 16)


def get_episode_number(name: str) -> int | None:
    match = re.search(r"(\d+) \[[0-9a-f]{8}\]", name, flags=re.I)
    return int(match.group(1)) if match else None


def get_mkv_info(path: Path) -> Any:
    result = subprocess.run(
        ["mkvmerge", "-J", str(path)],
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(result.stdout)


def get_subtitle_tracks(info: Any) -> list[tuple[int, str]]:
    tracks = []
    for track in info["tracks"]:
        if track["type"] != "subtitles":
            continue
        code = track["properties"].get("language", "und")
        if code not in LANGUAGES:
            raise ValueError(f"unknown subtitle language {code}")
        tracks.append((track["id"], LANGUAGES[code]))
    return tracks


def extract_text(ass_text: str) -> str:
    import ass_tag_parser

    return "".join(
        item.text
        for item in ass_tag_parser.parse_ass(ass_text)
        if isinstance(item, ass_tag_parser.AssText)
    ).replace("\\N", " ")


def get_episode_title(path: Path, track_id: int) -> str | None:
    import ass_parser

    result = subprocess.run(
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
    )
    ass_file = ass_parser.read_ass(result.stdout)

    titles: list[tuple[str, str]] = []
    for event in ass_file.events:
        if event.actor == "[episode title]" or (
            event.actor == "[title]" and "series" not in event.style_name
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


def read_release(path: Path) -> Release:
    if path.is_file():
        paths = [path]
    else:
        paths = sorted(p for p in path.iterdir() if p.suffix == ".mkv")
        if not paths:
            raise ValueError(f"no .mkv files in {path}")

    files = []
    for file_path in paths:
        tracks = get_subtitle_tracks(get_mkv_info(file_path))
        languages = list(dict.fromkeys(language for _, language in tracks))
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
                    get_episode_title(file_path, title_track[0])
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
    )


# --- the torrent ----------------------------------------------------------


def build_torrent(path: Path, torrent_path: Path) -> Any:
    import torf

    torrent = torf.Torrent(path=path, trackers=TRACKERS)
    torrent.piece_size = min(torrent.piece_size, MAX_PIECE_SIZE)

    def callback(_torrent: Any, _path: str, done: int, total: int) -> None:
        print(f"\rhashing {done}/{total} pieces", end="", file=sys.stderr)

    torrent.generate(callback=callback, interval=1)
    print(file=sys.stderr)
    torrent.write(torrent_path, overwrite=True)
    return torrent


# --- frost ------------------------------------------------------------------


def ssh_hostname(host: str) -> str:
    result = subprocess.run(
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


def seed_on_frost(path: Path, torrent_path: Path, info_hash: str) -> None:
    print(f"Copying {path.name} to {FROST}:{FROST_DATA_DIR}", file=sys.stderr)
    subprocess.run(
        [
            "rsync",
            "-a",
            "--partial",
            "--info=progress2",
            str(path),
            f"{FROST}:{FROST_DATA_DIR}/",
        ],
        check=True,
    )

    transmission = Transmission(ssh_hostname(FROST), FROST_RPC_PORT)
    transmission.call(
        "torrent-add",
        metainfo=base64.b64encode(torrent_path.read_bytes()).decode(),
        **{"download-dir": FROST_DOWNLOAD_DIR, "paused": False},
    )

    while True:
        (torrent,) = transmission.call(
            "torrent-get",
            ids=[info_hash],
            fields=["status", "percentDone", "recheckProgress", "error"],
        )["torrents"]
        if torrent["error"]:
            raise RuntimeError(f"transmission: error {torrent['error']}")
        if torrent["status"] in {1, 2}:  # waiting to verify, verifying
            progress = torrent["recheckProgress"] * 100
            print(
                f"\rfrost verifying {progress:.0f}%", end="", file=sys.stderr
            )
        elif torrent["percentDone"] == 1:
            print("\rfrost is seeding it" + " " * 10, file=sys.stderr)
            return
        elif torrent["status"] in {3, 4}:  # downloading: the data is off
            raise RuntimeError(
                "frost does not have all the data, "
                f"{torrent['percentDone'] * 100:.1f}% verified"
            )
        time.sleep(2)


# --- nebula -----------------------------------------------------------------


def ssh(host: str, command: str, **kwargs: Any) -> Any:
    return subprocess.run(["ssh", host, command], check=True, **kwargs)


def as_app_user(command: str) -> str:
    return f"sudo -u {NEBULA_USER} -H {command}"


def check_on_site(release_json: str) -> str:
    result = subprocess.run(
        [
            "ssh",
            NEBULA,
            as_app_user(
                f"{NEBULA_APP_DIR}/.venv/bin/python"
                f" {NEBULA_APP_DIR}/app/manage.py add_release --check -"
            ),
        ],
        input=release_json,
        capture_output=True,
        text=True,
    )
    if result.returncode:
        raise RuntimeError(f"the site refuses the release: {result.stderr}")
    return result.stdout.strip()


def parse_at(text: str, now: datetime) -> datetime | None:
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


def unit_files(release_id: str, name: str, at: datetime | None) -> dict:
    service = f"""[Unit]
Description=Publish {name}
StartLimitIntervalSec=1d
StartLimitBurst=20

[Service]
Type=oneshot
User={NEBULA_USER}
WorkingDirectory={NEBULA_RELEASES_DIR}/{release_id}
EnvironmentFile={NEBULA_ENV}
ExecStart={NEBULA_UV} run --quiet --script release.py publish .
Restart=on-failure
RestartSec=15min
"""
    files = {f"oc-release-{release_id}.service": service}
    if at:
        files[f"oc-release-{release_id}.timer"] = f"""[Unit]
Description=Publish {name} at {at:%Y-%m-%d %H:%M %Z}

[Timer]
OnCalendar={at:%Y-%m-%d %H:%M:%S} Europe/Warsaw
Persistent=true
AccuracySec=1s

[Install]
WantedBy=timers.target
"""
    return files


def queue_on_nebula(
    release_id: str,
    release: Release,
    torrent_path: Path,
    at: datetime | None,
) -> None:
    target = f"{NEBULA_RELEASES_DIR}/{release_id}"
    staging = f"/tmp/oc-release-{release_id}"

    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        (tmp_path / "release.json").write_text(
            json.dumps(asdict(release), indent=2, ensure_ascii=False)
        )
        (tmp_path / "release.py").write_bytes(Path(__file__).read_bytes())
        (tmp_path / "release.torrent").write_bytes(torrent_path.read_bytes())
        for name, text in unit_files(release_id, release.name, at).items():
            (tmp_path / name).write_text(text)
        subprocess.run(
            ["scp", "-q", "-r", tmp, f"{NEBULA}:{staging}"], check=True
        )

    units = " ".join(unit_files(release_id, release.name, at))
    enable = (
        f"systemctl enable --now oc-release-{release_id}.timer"
        if at
        else f"systemctl start --no-block oc-release-{release_id}.service"
    )
    calendar_check = (
        f"systemd-analyze calendar '{at:%Y-%m-%d %H:%M:%S} Europe/Warsaw'"
        " >/dev/null"
        if at
        else ""
    )
    script = f"""set -eu
{calendar_check}
install -d -o {NEBULA_USER} -g {NEBULA_USER} -m 750 {target}
install -o {NEBULA_USER} -g {NEBULA_USER} -m 640 \\
    {staging}/release.json {staging}/release.py {staging}/release.torrent \\
    {target}/
cd {staging}
install -m 644 {units} {UNIT_DIR}/
rm -rf {staging}
cd {target}
sudo -u {NEBULA_USER} -H {NEBULA_UV} sync --quiet --script release.py
systemctl daemon-reload
{enable}
"""
    ssh(NEBULA, f"sudo sh -c {shlex.quote(script)}")


def prepare(args: argparse.Namespace) -> None:
    path: Path = args.path.resolve()
    if not path.exists():
        raise FileNotFoundError(path)

    now = datetime.now(TZ)
    at = parse_at(args.at, now)

    print("Reading the files", file=sys.stderr)
    release = read_release(path)

    cache = Path(tempfile.gettempdir()) / "oc-release"
    cache.mkdir(exist_ok=True)
    torrent_path = cache / f"{release.name}.torrent"
    torrent = build_torrent(path, torrent_path)
    release.magnet = str(torrent.magnet())
    release_id = torrent.infohash[:8]

    site_check = check_on_site(
        json.dumps(
            {
                "project": release.project,
                "release_date": now.isoformat(),
                "links": [release.magnet],
                "files": [asdict(file) for file in release.files],
            }
        )
    )

    print()
    print(f"Release:  {release.name}{' (batch)' if release.is_batch else ''}")
    print(f"Project:  {release.project}")
    print(f"Torrent:  {torrent_path} ({torrent.infohash})")
    print(f"When:     {f'{at:%a %Y-%m-%d %H:%M %Z}' if at else 'right away'}")
    print(f"Site:     {site_check}")
    print("Files:")
    for file in release.files:
        print(
            f"  v{file.file_version}"
            f" {file.episode_number if file.episode_number is not None else '-':>3}"
            f" [{','.join(file.languages)}]"
            f" {file.episode_title or '(no episode title)'}"
        )
        print(f"      {file.file_name}")
    print()

    if args.dry_run:
        print("Dry run: nothing was copied, seeded or queued.")
        return

    if not args.yes:
        answer = input(f"Seed on {FROST} and queue on {NEBULA}? [y/N] ")
        if answer.strip().lower() != "y":
            print("Not queued.")
            return

    seed_on_frost(path, torrent_path, torrent.infohash)
    queue_on_nebula(release_id, release, torrent_path, at)
    print(f"Queued as {release_id}; see `release list`.")


def list_releases(_args: argparse.Namespace) -> None:
    script = f"""
systemctl list-timers --all --no-pager 'oc-release-*'
echo
for dir in {NEBULA_RELEASES_DIR}/*/; do
    [ -d "$dir" ] || continue
    id=$(basename "$dir")
    state=$(systemctl show -P ActiveState "oc-release-$id.service")
    result=$(systemctl show -P Result "oc-release-$id.service")
    links=$(sudo -u {NEBULA_USER} cat "$dir/state.json" 2>/dev/null \\
        | grep -c '"https://' || true)
    echo "$id  service: $state/$result  links posted: $links"
done
"""
    ssh(NEBULA, f"sudo sh -c {shlex.quote(script)}")


def cancel(args: argparse.Namespace) -> None:
    release_id = args.id
    if not re.fullmatch(r"[0-9a-f]{8}", release_id):
        raise ValueError(f"not a release ID: {release_id}")
    script = f"""set -eu
systemctl disable --now oc-release-{release_id}.timer 2>/dev/null || true
systemctl stop oc-release-{release_id}.service 2>/dev/null || true
rm -f {UNIT_DIR}/oc-release-{release_id}.timer \\
    {UNIT_DIR}/oc-release-{release_id}.service
systemctl daemon-reload
rm -rf {NEBULA_RELEASES_DIR}/{release_id}
echo "cancelled {release_id}"
"""
    ssh(NEBULA, f"sudo sh -c {shlex.quote(script)}")


# --- nebula, at the queued time ------------------------------------------


def publish_nyaa(release: Release, torrent_path: Path) -> str:
    import requests

    data = {
        "torrent_data": json.dumps(
            {
                "name": release.name,
                "category": NYAA_CATEGORY,
                "information": NYAA_INFO,
                "description": "",
                "anonymous": False,
                "hidden": False,
                "complete": release.is_batch,
                "remake": False,
                "trusted": True,
            }
        )
    }
    with torrent_path.open("rb") as handle:
        response = requests.post(
            NYAA_URL,
            auth=(os.environ["NYAA_SI_USER"], os.environ["NYAA_SI_PASS"]),
            data=data,
            files={"torrent": (f"{release.name}.torrent", handle)},
            timeout=120,
        )
    response.raise_for_status()
    result = response.json()
    if result.get("errors"):
        raise RuntimeError(f"nyaa.si: {result['errors']}")
    return result["url"]


def publish_anidex(release: Release, torrent_path: Path) -> str:
    import requests

    data = {
        "api_key": os.environ["ANIDEX_API_KEY"],
        "group_id": os.environ["ANIDEX_GROUP_ID"],
        "subcat_id": ANIDEX_CATEGORY,
        "lang_id": ANIDEX_LANGUAGE,
        "tt_api": 1,
        "private": 0,
    }
    with torrent_path.open("rb") as handle:
        response = requests.post(
            ANIDEX_URL,
            data=data,
            files={"file": (f"{release.name}.torrent", handle)},
            timeout=120,
        )
    response.raise_for_status()
    if not response.text.startswith("https://"):
        raise RuntimeError(f"anidex.info: {response.text}")
    return response.text.strip()


def publish(args: argparse.Namespace) -> None:
    directory: Path = args.dir
    data = json.loads((directory / "release.json").read_text())
    release = Release(
        name=data["name"],
        project=data["project"],
        is_batch=data["is_batch"],
        files=[ReleaseFile(**file) for file in data["files"]],
        magnet=data["magnet"],
    )
    torrent_path = directory / "release.torrent"
    state_path = directory / "state.json"
    state = json.loads(state_path.read_text()) if state_path.exists() else {}

    def save() -> None:
        state_path.write_text(json.dumps(state, indent=2))

    # the release date is fixed on the first attempt so that retries update
    # the same release on the site
    state.setdefault("release_date", datetime.now(TZ).isoformat())
    links = state.setdefault("links", {})
    save()

    failed = []
    for site, publisher in [
        ("nyaa.si", publish_nyaa),
        ("anidex.info", publish_anidex),
    ]:
        if site in links:
            continue
        try:
            links[site] = publisher(release, torrent_path)
            print(f"{site}: {links[site]}")
        except Exception as ex:
            print(f"{site}: {ex}", file=sys.stderr)
            failed.append(site)
        save()

    result = subprocess.run(
        [
            f"{NEBULA_APP_DIR}/.venv/bin/python",
            f"{NEBULA_APP_DIR}/app/manage.py",
            "add_release",
            "-",
        ],
        input=json.dumps(
            {
                "project": release.project,
                "release_date": state["release_date"],
                "links": [release.magnet, *links.values()],
                "files": [asdict(file) for file in release.files],
            }
        ),
        text=True,
    )
    if result.returncode:
        failed.append("oldcastle.moe")

    if failed:
        sys.exit(f"failed: {', '.join(failed)}; will retry")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    subparsers = parser.add_subparsers(dest="mode", required=True)

    prepare_parser = subparsers.add_parser(
        "prepare", help="seed on frost and queue the publish on nebula"
    )
    prepare_parser.add_argument(
        "path", type=Path, help="the .mkv, or the directory of a batch"
    )
    prepare_parser.add_argument(
        "--at",
        default=DEFAULT_AT,
        help=f'when to publish, Europe/Warsaw (default: "{DEFAULT_AT}")',
    )
    prepare_parser.add_argument(
        "-n",
        "--dry-run",
        action="store_true",
        help="read the files, make the torrent and check the site, but "
        "copy, seed and queue nothing",
    )
    prepare_parser.add_argument(
        "-y", "--yes", action="store_true", help="don't ask before queueing"
    )
    prepare_parser.set_defaults(func=prepare)

    list_parser = subparsers.add_parser("list", help="show the releases")
    list_parser.set_defaults(func=list_releases)

    cancel_parser = subparsers.add_parser("cancel", help="drop a release")
    cancel_parser.add_argument("id", help="the release ID, from list")
    cancel_parser.set_defaults(func=cancel)

    publish_parser = subparsers.add_parser(
        "publish", help="post the release (nebula runs this)"
    )
    publish_parser.add_argument(
        "dir", type=Path, help="the directory with release.json"
    )
    publish_parser.set_defaults(func=publish)

    return parser.parse_args()


def main() -> None:
    args = parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
