#!/bin/bash
# Runs INSIDE the throwaway Lima VM, as root, one phase per call (bin/pr-vm copies it in and calls it). TKT-239.
#
#   guest-run.sh prepare    (network on)  OS packages, the wheelhouse and the build venv, from the tarball in /tmp/lesto-src.tgz
#   guest-run.sh harden     (every run)   drop all outbound traffic, then prove it as the unprivileged test user
#   guest-run.sh unpack     extract /tmp/lesto-src.tgz as the unprivileged user (never root)
#   guest-run.sh run        both legs (SQLite, then PostgreSQL) as the unprivileged user; prints RESULT lines
#
# Everything the host reads back is a line "RESULT <kind> ...". The host takes only known kinds and short, safe
# values from them (bin/pr-vm), and treats everything else as noise. The code under test runs as the user `prrun`,
# which has no sudo and cannot change the firewall; it can still print fake RESULT lines, so a result block is
# evidence, not proof, and the diff is read first (docs/runbooks/pr-vm.md).
export LC_ALL=C
set -u

MARKER=/etc/lesto-pr-vm
PRUSER=prrun
PRHOME=/home/$PRUSER
WORK=$PRHOME/work
SRC=/tmp/lesto-src.tgz          # prepare: the maintainer's tree
BUNDLE=/tmp/lesto-src.bundle   # run: the commit under test, with its history
WHEELS=/opt/lesto-wheelhouse
BUILDVENV=/opt/lesto-build-venv
PGROOT=/run/lesto-pg
PGPORT=55432
NET_PROBE_SECS=3
TRACE_LINES=600
TRACE_COLS=400

out() { printf '%s\n' "$*"; }
res() { printf 'RESULT %s\n' "$*"; }

guard_guest() {   # refuse anywhere but the throwaway guest built by `bin/pr-vm prepare`
    [ "$(uname -s)" = Linux ] || { out "refused: not Linux"; exit 2; }
    [ -e /Users ] && { out "refused: /Users exists, this is not the guest"; exit 2; }
    case $(hostname) in lesto-pr-*|lima-lesto-pr-*) ;; *) out "refused: hostname is not lesto-pr-*"; exit 2 ;; esac
    [ "$(id -u)" = 0 ] || { out "refused: run as root"; exit 2; }
    [ -f "$MARKER" ] || [ "${1:-}" = prepare ] || { out "refused: no $MARKER (run bin/pr-vm prepare)"; exit 2; }
}

as_pr() { sudo -n -u "$PRUSER" -H env -i HOME="$PRHOME" PATH=/usr/local/bin:/usr/bin:/bin LC_ALL=C.UTF-8 "$@"; }

phase_prepare() {
    export DEBIAN_FRONTEND=noninteractive
    apt-get update -q || exit 1
    apt-get install -y -q --no-install-recommends python3 python3-venv python3-pip git nodejs nftables unzip \
        ca-certificates tar gzip postgresql sudo procps || exit 1
    systemctl disable --now postgresql >/dev/null 2>&1   # the packaged cluster is not used; each run makes its own
    id "$PRUSER" >/dev/null 2>&1 || useradd --create-home --shell /bin/bash "$PRUSER" || exit 1
    rm -rf /opt/lesto-prepare && mkdir -p /opt/lesto-prepare && tar -xzf "$SRC" -C /opt/lesto-prepare || exit 1
    rm -rf "$WHEELS" "$BUILDVENV"; mkdir -p "$WHEELS"
    # the hash-pinned locks of the maintainer's own tree: wheels are fetched now, while the network is on
    python3 -m pip download --no-input --disable-pip-version-check --require-hashes -d "$WHEELS" \
        -r /opt/lesto-prepare/requirements/runtime.lock -r /opt/lesto-prepare/requirements/postgres.lock \
        -r /opt/lesto-prepare/requirements/build.lock || exit 1
    python3 -m venv "$BUILDVENV" || exit 1
    "$BUILDVENV/bin/python" -m pip install --no-input --disable-pip-version-check --require-hashes --no-index \
        --find-links "$WHEELS" -r /opt/lesto-prepare/requirements/build.lock || exit 1
    chmod -R a+rX "$WHEELS" "$BUILDVENV"
    rm -rf /opt/lesto-prepare "$SRC"
    echo "lesto-pr-vm base prepared $(date -u +%FT%TZ)" > "$MARKER"
    out "prepared"
}

phase_harden() {
    nft flush ruleset
    nft -f - <<'RULES' || { res "probe fail firewall-not-applied"; exit 1; }
table inet lesto_pr {
  chain output {
    type filter hook output priority 0; policy drop;
    oif "lo" accept
    ct state established,related accept
    # the SSH session that is running this very script began before conntrack saw it, so it counts as new: let sshd's
    # own replies out by source port. Only root can bind a port below 1024; the test user cannot send from 22.
    tcp sport 22 accept
  }
}
RULES
    # prove it as the test user: no route out, no name resolution, no way to the host (the default gateway)
    local gw ok=1 target
    gw=$(ip route show default | awk '{print $3; exit}')
    for target in "1.1.1.1 443" "9.9.9.9 53" "${gw:-192.168.5.2} 7777" "${gw:-192.168.5.2} 22"; do
        # shellcheck disable=SC2086
        if as_pr timeout $((NET_PROBE_SECS + 2)) python3 -c '
import socket, sys
s = socket.socket(); s.settimeout(float(sys.argv[3]))
try:
    s.connect((sys.argv[1], int(sys.argv[2])))
except OSError:
    sys.exit(0)
sys.exit(1)' $target $NET_PROBE_SECS; then :; else ok=0; res "probe fail reached-${target// /:}"; fi
    done
    if as_pr timeout 5 python3 -c 'import socket,sys
try:
    socket.getaddrinfo("example.com", 80); sys.exit(1)
except OSError:
    sys.exit(0)'; then :; else ok=0; res "probe fail dns-works"; fi
    if [ "$ok" = 1 ]; then res "probe ok outbound-blocked"; else exit 1; fi
}

phase_unpack() {
    as_pr rm -rf "$WORK"; as_pr mkdir -p "$WORK" || exit 1
    chmod a+r "$BUNDLE"
    # a clone of the bundle (never a checkout of anything else): history and tags are what the suite expects
    as_pr git clone -q --no-hardlinks -b run "$BUNDLE" "$WORK/src" || { out "unpack failed"; exit 1; }
    rm -f "$BUNDLE"
    res "info os $(. /etc/os-release && echo "$PRETTY_NAME")"
    res "info arch $(uname -m)"
    res "info python $(as_pr python3 -c 'import platform; print(platform.python_version())')"
    res "info node $(as_pr node --version 2>/dev/null || echo none)"
    res "info postgresql $(ls /usr/lib/postgresql 2>/dev/null | sort -n | tail -n 1)"
}

# (the role is a superuser, like the service container of the public workflow: the suite creates roles and extensions
# and kills backends; the cluster is throwaway, loopback-only, and gone with the VM)

# summary of one leg from the unittest output file: ran failures errors skipped, then the failing test names
summarise() {   # leg logfile rc secs
    local leg=$1 log=$2 rc=$3 secs=$4 ran fail err skip line
    ran=$(grep -E '^Ran [0-9]+ tests? in' "$log" | tail -n 1 | awk '{print $2}')
    line=$(grep -E '^(OK|FAILED)( |$)' "$log" | tail -n 1)
    fail=$(printf '%s' "$line" | sed -n 's/.*failures=\([0-9]*\).*/\1/p')
    err=$(printf '%s' "$line" | sed -n 's/.*errors=\([0-9]*\).*/\1/p')
    skip=$(printf '%s' "$line" | sed -n 's/.*skipped=\([0-9]*\).*/\1/p')
    res "leg $leg rc=$rc ran=${ran:-0} failures=${fail:-0} errors=${err:-0} skipped=${skip:-0} secs=$secs"
    grep -E '^(FAIL|ERROR): ' "$log" | sort -u | head -n 25 | while read -r kind name rest; do
        res "failed $leg ${name} ${rest%%)*})"
    done
    [ "$rc" = 0 ] || traces "$leg" "$log"
}

# The clone is deleted after the run, so why a leg failed goes out with it (TKT-267): unittest's ERROR/FAIL blocks,
# or the end of the output when it has none (a timeout, a crash). The host filters and caps these lines.
traces() {   # leg logfile
    local start
    start=$(grep -n -m 1 -E '^(ERROR|FAIL): ' "$2" | cut -d: -f1)
    if [ -n "$start" ]; then tail -n "+$start" "$2"; else tail -n 60 "$2"; fi \
        | head -n $TRACE_LINES | cut -c "1-$TRACE_COLS" | sed "s/^/RESULT trace $1 /"
}

run_leg() {   # leg extra-env... ; the test output goes to a file, only the summary leaves the guest
    local leg=$1; shift
    local log=/var/tmp/lesto-pr-$leg.log rc t0 t1
    t0=$(date +%s)
    as_pr sh -c "cd '$WORK/src' && rm -rf .venv && PIP_NO_INDEX=1 PIP_FIND_LINKS='$WHEELS' bin/setup --postgres --python /usr/bin/python3" \
        >"/var/tmp/lesto-pr-setup-$leg.log" 2>&1
    if [ $? != 0 ]; then
        t1=$(date +%s); tail -n 5 "/var/tmp/lesto-pr-setup-$leg.log" | sed 's/^/setup: /'
        res "leg $leg rc=1 ran=0 failures=0 errors=0 skipped=0 secs=$((t1 - t0)) setup-failed"; return
    fi
    as_pr env TMPDIR="$WORK/tmp" LESTO_TEST_BUILD_PYTHON="$BUILDVENV/bin/python" "$@" \
        sh -c "mkdir -p '$WORK/tmp'; cd '$WORK/src' && exec timeout 1500 bin/test --require test_ui_logic" >"$log" 2>&1
    rc=$?
    t1=$(date +%s)
    summarise "$leg" "$log" "$rc" $((t1 - t0))
}

phase_run() {
    # no secrets and no cluster state of the host exist here; the only environment the tests get is set below
    run_leg sqlite
    local ver pw
    ver=$(ls /usr/lib/postgresql | sort -n | tail -n 1)
    pw=$(head -c 24 /dev/urandom | base64 | tr -dc 'A-Za-z0-9' | head -c 24)
    mkdir -p "$PGROOT" && chown postgres:postgres "$PGROOT" && chmod 700 "$PGROOT"
    sudo -n -u postgres "/usr/lib/postgresql/$ver/bin/initdb" -D "$PGROOT/data" -U postgres -E UTF8 --locale=C.UTF-8 \
        --auth-local=peer --auth-host=scram-sha-256 >/dev/null 2>&1 \
        && sudo -n -u postgres "/usr/lib/postgresql/$ver/bin/pg_ctl" -D "$PGROOT/data" -l "$PGROOT/log" -w start \
            -o "-c listen_addresses=127.0.0.1 -c port=$PGPORT -c unix_socket_directories=$PGROOT -c max_connections=200" >/dev/null 2>&1 \
        && sudo -n -u postgres psql -q -h "$PGROOT" -p "$PGPORT" -U postgres -c "CREATE ROLE lesto LOGIN SUPERUSER PASSWORD '$pw'" \
            -c "CREATE DATABASE lesto_test OWNER lesto" >/dev/null 2>&1
    if [ $? != 0 ]; then
        res "leg postgres rc=1 ran=0 failures=0 errors=0 skipped=0 secs=0 postgres-did-not-start"; return
    fi
    run_leg postgres "LESTO_TEST_DATABASE_URL=postgresql://lesto:$pw@127.0.0.1:$PGPORT/lesto_test" LESTO_TEST_REQUIRE_POSTGRES=1
    sudo -n -u postgres "/usr/lib/postgresql/$ver/bin/pg_ctl" -D "$PGROOT/data" -m immediate stop >/dev/null 2>&1
}

main() {
    guard_guest "${1:-}"
    case ${1:-} in
        prepare) phase_prepare ;;
        harden) phase_harden ;;
        unpack) phase_unpack ;;
        run) phase_run ;;
        *) out "usage: guest-run.sh prepare|harden|unpack|run"; exit 2 ;;
    esac
}
main "$@"
