#!/bin/sh
# Get nyaa.si's tracker to take each release frost seeds, once it is out.
#
# nyaa.si's tracker turns a torrent away until the torrent is posted there,
# and transmission, turned away while frost seeded it ahead of time, waits
# up to an hour before it asks again. This asks again at once: it reads
# the site's feed, which lists a release once it is out, with its magnet
# and its nyaa.si page, and has transmission announce each of those
# torrents whose last announce to nyaa.si's tracker failed, or that the
# tracker answered with "not authorized": that comes as a warning on a
# reply transmission counts as a success, so it alone shows on the
# torrent, not on the tracker. Nothing reaches
# frost from outside; frost asks. A torrent nyaa.si's tracker has taken is
# left alone, so running it often costs a request to the site and one to
# transmission.
#
# DSM's Task Scheduler runs it every 5 minutes (`just install-frost` puts
# it in ~/bin on frost). FEED_URL, RPC_URL and TRACKER override where it
# looks, for the tests.
set -eu

FEED_URL=${FEED_URL:-https://oldcastle.moe/feed/}
RPC_URL=${RPC_URL:-http://localhost:9091/transmission/rpc}
TRACKER=${TRACKER:-nyaa.tracker.wf}

headers=$(mktemp)
trap 'rm -f "$headers"' EXIT
session=

# rpc JSON: call transmission, answering its 409 with the session id it
# hands out; print the reply
rpc() {
    for _ in 1 2; do
        body=$(curl -sS --max-time 30 -D "$headers" \
            -H "X-Transmission-Session-Id: $session" -d "$1" "$RPC_URL")
        if grep -q '^HTTP/[0-9.]* 409' "$headers"; then
            session=$(sed -n 's/^X-Transmission-Session-Id: *//ip' "$headers" | tr -d '\r')
            continue
        fi
        printf '%s\n' "$body"
        return 0
    done
    echo "transmission gave no session id" >&2
    return 1
}

# The info hashes of the releases in the feed that are on nyaa.si.
hashes=$(curl -fsS --max-time 30 "$FEED_URL" | awk '
    BEGIN { RS = "</entry>" }
    /nyaa\.si\/view\// {
        while (match($0, /btih:[0-9a-fA-F]+/)) {
            print tolower(substr($0, RSTART + 5, RLENGTH - 5))
            $0 = substr($0, RSTART + RLENGTH)
        }
    }' | sort -u)
[ -n "$hashes" ] || exit 0

ids=$(printf '%s\n' "$hashes" | jq -R . | jq -sc .)
stuck=$(rpc "{\"method\":\"torrent-get\",\"arguments\":{\"ids\":$ids,\"fields\":[\"hashString\",\"name\",\"error\",\"errorString\",\"trackerStats\"]}}" |
    jq -r --arg tracker "$TRACKER" '
        .arguments.torrents[]
        | select(
            any(.trackerStats[]; (.announce | contains($tracker)) and (.lastAnnounceSucceeded | not))
            # error 1 and 2: a warning or an error from a tracker
            or ((.error == 1 or .error == 2) and (.errorString | test("not authorized"; "i")))
        )
        | "\(.hashString) \(.name)"')

printf '%s\n' "$stuck" | while read -r hash name; do
    [ -n "$hash" ] || continue
    rpc "{\"method\":\"torrent-reannounce\",\"arguments\":{\"ids\":[\"$hash\"]}}" >/dev/null
    echo "announced again: $name"
done
