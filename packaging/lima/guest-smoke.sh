#!/bin/bash
# guest-smoke.sh: the part of bin/lima-matrix that runs INSIDE a throwaway Lima VM, as root (TKT-191, TKT-204, TKT-207).
#
#   sudo bash /tmp/lesto-guest-smoke.sh <phase>
#
# Phases: unpack, install, check, repair, uninstall, purge. The host copies this file and the zip (/tmp/lesto-under-test.zip)
# in with `limactl copy`. Every verdict is one line `RESULT <step> PASS|FAIL <detail>` that the host collects; the
# steps are install, status, port, health, repair, uninstall and purge. Nothing here knows the live board: the port
# is read from /etc/lesto/config.env, never assumed.
export LC_ALL=C
set -u

ZIP=/tmp/lesto-under-test.zip
WORK=/root/lesto-matrix
OPT=/opt/lesto
CONFIG=/etc/lesto/config.env
DATA_DIR=/var/lib/lesto
LOG_DIR=/var/log/lesto
UNIT=lesto.service
UNIT_FILE=/etc/systemd/system/$UNIT
STATE=$WORK/state

result() { printf 'RESULT %s %s %s\n' "$1" "$2" "$3"; }
ok()   { result "$1" PASS "$2"; }
fail() { result "$1" FAIL "$2"; FAILED=1; }
FAILED=0

kv() { [ -r "$1" ] && sed -n "s/^[[:space:]]*$2[[:space:]]*=[[:space:]]*//p" "$1" | tail -n 1 | sed "s/[[:space:]]*\$//; s/^[\"']//; s/[\"']\$//"; }
cfg_port() { kv "$CONFIG" LESTO_PORT; }
cfg_host() { local h; h=$(kv "$CONFIG" LESTO_HOST); case $h in ''|0.0.0.0|::) echo 127.0.0.1 ;; *) echo "$h" ;; esac; }

listening() {   # is anything accepting connections on host $1 port $2
    python3 -c 'import socket,sys
s = socket.socket(); s.settimeout(2)
try: s.connect((sys.argv[1], int(sys.argv[2])))
except OSError: sys.exit(1)' "$1" "$2"
}

health_code() {
    python3 -c 'import sys, urllib.request
try: print(urllib.request.urlopen(sys.argv[1], timeout=5).status)
except Exception as e: print(getattr(e, "code", "error"))' "http://$(cfg_host):$(cfg_port)/api/v1/health"
}

wait_health() {   # up to 90 s
    local i=0 c=
    while [ "$i" -lt 90 ]; do c=$(health_code); [ "$c" = 200 ] && return 0; sleep 1; i=$((i + 1)); done
    echo "$c"; return 1
}

ensure_unzip() {   # real unzip restores mode bits and symlinks; the python zipfile module does neither
    command -v unzip >/dev/null 2>&1 && return 0
    if command -v apt-get >/dev/null 2>&1; then DEBIAN_FRONTEND=noninteractive apt-get install -y unzip >&2
    elif command -v dnf >/dev/null 2>&1; then dnf install -y unzip >&2
    else echo "no apt-get or dnf to install unzip with" >&2; return 1; fi
    command -v unzip >/dev/null 2>&1
}

unpack() {
    rm -rf "$WORK/zip" "$WORK/dir"; mkdir -p "$WORK/zip" || return 1
    ensure_unzip || { echo "unzip is not available and could not be installed"; return 1; }
    unzip -q "$ZIP" -d "$WORK/zip" || { echo "unzip failed on $ZIP"; return 1; }
    DIR=$(ls -d "$WORK"/zip/lesto-*/ 2>/dev/null | head -n 1); DIR=${DIR%/}
    [ -n "$DIR" ] && [ -f "$DIR/install.sh" ] && [ -f "$DIR/uninstall.sh" ] \
        || { echo "the zip has no install.sh and uninstall.sh"; return 1; }
    [ -x "$DIR/install.sh" ] || { echo "install.sh lost its mode bits in the unpack"; return 1; }
    printf '%s\n' "$DIR" > "$WORK/dir"
}
dir() { cat "$WORK/dir" 2>/dev/null; }

# ---- what "gone" means: no unit, no process, no port, no program tree
assert_gone() {   # step, port (may be empty)
    local step=$1 port=$2 bad=""
    [ -e "$UNIT_FILE" ] && bad="$bad unit-file"
    systemctl is-active --quiet "$UNIT" 2>/dev/null && bad="$bad unit-active"
    systemctl list-unit-files "$UNIT" 2>/dev/null | grep -q "^$UNIT" && bad="$bad unit-known"
    pgrep -f "^$OPT/|[ /]$OPT/python" >/dev/null 2>&1 && bad="$bad process"
    pgrep -u lesto >/dev/null 2>&1 && bad="$bad service-user-process"
    [ -n "$port" ] && listening 127.0.0.1 "$port" && bad="$bad port-$port"
    [ -e "$OPT" ] && bad="$bad $OPT"
    echo "$bad"
}

phase_install() {
    local out rc
    out=$(bash "$(dir)/install.sh" --unattended --yes 2>&1); rc=$?
    printf '%s\n' "$out" | tail -n 15 >&2
    [ "$rc" = 0 ] && ok install "install.sh exit 0" || fail install "install.sh exit $rc"
}

phase_check() {   # status, port, health
    local step_prefix=$1 out port host code
    out=$("$OPT/bin/lesto" service status 2>&1)
    if printf '%s\n' "$out" | grep -q ': running'; then ok "${step_prefix}status" "lesto service status says running"
    else fail "${step_prefix}status" "$(printf '%s' "$out" | tr '\n' ' ' | cut -c1-200)"; fi
    port=$(cfg_port); host=$(cfg_host)
    if [ -z "$port" ]; then fail "${step_prefix}port" "no LESTO_PORT in $CONFIG"
    elif ! listening "$host" "$port"; then fail "${step_prefix}port" "nothing listens on $host:$port (from $CONFIG)"
    else ok "${step_prefix}port" "$host:$port (from $CONFIG)"; printf '%s\n' "$port" > "$STATE.port"; fi
    if code=$(wait_health); then ok "${step_prefix}health" "GET /api/v1/health 200 on $port"
    else fail "${step_prefix}health" "no 200 within 90 s (last: $code)"; fi
}

phase_repair() {   # re-run install.sh over the running install (same version: repair; the data and port stay)
    local before after out rc
    before=$(cat "$STATE.port" 2>/dev/null)
    out=$(bash "$(dir)/install.sh" --unattended --yes 2>&1); rc=$?
    printf '%s\n' "$out" | tail -n 15 >&2
    if [ "$rc" != 0 ]; then fail repair "install.sh re-run exit $rc"; return; fi
    after=$(cfg_port)
    if [ "$before" != "$after" ]; then fail repair "port moved from '$before' to '$after'"; return; fi
    if wait_health >/dev/null && "$OPT/bin/lesto" service status 2>&1 | grep -q ': running'; then
        ok repair "re-run exit 0, still running and healthy on $after"
    else fail repair "re-run exit 0 but the service is not running and healthy"; fi
}

phase_uninstall() {   # keeps the data and settings
    local out rc bad kept=""
    out=$(bash "$(dir)/uninstall.sh" 2>&1); rc=$?
    printf '%s\n' "$out" | tail -n 15 >&2
    bad=$(assert_gone uninstall "$(cat "$STATE.port" 2>/dev/null)")
    [ -d "$DATA_DIR" ] || kept="$kept missing:$DATA_DIR"
    [ -f "$CONFIG" ] || kept="$kept missing:$CONFIG"
    if [ "$rc" = 0 ] && [ -z "$bad" ] && [ -z "$kept" ]; then ok uninstall "exit 0, nothing left running, data and settings kept"
    else fail uninstall "exit $rc;${bad:+ left:$bad;}${kept:+ $kept}"; fi
}

phase_purge() {
    local out rc bad left=""
    out=$(bash "$(dir)/uninstall.sh" --purge --yes 2>&1); rc=$?
    printf '%s\n' "$out" | tail -n 15 >&2
    bad=$(assert_gone purge "$(cat "$STATE.port" 2>/dev/null)")
    local p
    for p in "$DATA_DIR" /etc/lesto "$LOG_DIR"; do [ -e "$p" ] && left="$left $p"; done
    getent passwd lesto >/dev/null 2>&1 && left="$left user:lesto"
    if [ "$rc" = 0 ] && [ -z "$bad" ] && [ -z "$left" ]; then ok purge "exit 0, no unit, process, port, data, settings, logs or account left"
    else fail purge "exit $rc;${bad:+ left:$bad;}${left:+ also:$left}"; fi
}

main() {
    local phase=${1:-}
    [ "$(id -u)" = 0 ] || { echo "guest-smoke.sh: run as root" >&2; exit 2; }
    [ "$(uname -s)" = Linux ] || { echo "guest-smoke.sh: this belongs in the Linux VM, never on the Mac" >&2; exit 2; }
    mkdir -p "$WORK"
    case $phase in
        unpack)    unpack || { fail install "cannot unpack $ZIP"; exit 1; } ;;
        install)   phase_install ;;
        check)     phase_check "" ;;
        repair)    phase_repair ;;
        uninstall) phase_uninstall ;;
        purge)     phase_purge ;;
        *) echo "usage: guest-smoke.sh unpack|install|check|repair|uninstall|purge" >&2; exit 2 ;;
    esac
    [ "$FAILED" = 0 ]
}
main "$@"
