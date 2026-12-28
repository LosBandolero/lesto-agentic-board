#!/bin/bash
# install.sh: install, upgrade or repair Lesto from an unpacked release zip, and run it as a system service
# (ADR-0013 section 6; TKT-198 Linux, TKT-199 macOS).
#
#   sudo bash install.sh [--unattended] [--answers-file FILE] [--reconfigure] [--yes] [--dry-run] [--help]
#
# Run it with `bash`, never as ./install.sh (ADR-0013 section 9: bash reads the file, it never execs a download
# that may be quarantined). It is a THIN bootstrap: everything that can run once the bundled Python is on disk is
# `lesto setup` (the wizard), `lesto snapshot` and `lesto service`; this file only does what must happen before
# and around them (preflight, guards, the version comparison, the tree swap, the service account, the health wait,
# the rollback, the first admin token).
#
# Layout of this file
#   1. fixed paths and timings     the ONLY place a path or timeout appears; there are no overrides (TKT-176's
#                                  lesson: an exported test root is a loaded gun in an operator's shell). The tests
#                                  rewrite a copy of this block, never the environment.
#   2. shared helpers              output, version compare, config reads, health, snapshot/upgrade/rollback, token
#   3. Linux section               os_linux_*: preflight, guards, service account, directories
#   4. macOS section               os_macos_*: STUBS (TKT-199 fills them in); they exit 2
#   5. main
#
# Exit codes: 0 done (or nothing to do); 1 failed while acting (a rollback may have run; the message says what
# state the machine is in); 2 refused before anything was changed (or the wizard refused), the message says why.

export LC_ALL=C
set -u
umask 022

# ------------------------------------------------------------------------------------------------ 1. fixed paths
# BEGIN FIXED PATHS
OPT=/opt/lesto
OPT_NEW=/opt/lesto.new
OPT_PREV=/opt/lesto.prev
OPT_FAILED=/opt/lesto.failed
CONF_DIR=/etc/lesto
CONFIG=/etc/lesto/config.env
ADMIN_TOKEN_DEFAULT=/etc/lesto/admin-token
DATA_DIR=/var/lib/lesto
LOG_DIR=/var/log/lesto
BIN_LINK=/usr/local/bin/lesto
SYSTEMD_RUN=/run/systemd/system
SYSTEMD_ETC=/etc/systemd/system
SYSTEMD_LIB=/usr/lib/systemd/system
HOMES=/home
ROOT_HOME=/root
OS_RELEASE=/etc/os-release
INSTALL_LOCK=/run/lesto-install.lock
HEALTH_WAIT=60
STOP_WAIT=60
# END FIXED PATHS

SERVICE_USER=lesto            # macOS: _lesto (TKT-199)
HEALTH_PATH=/api/v1/health
DEFAULT_PORT=7654
GLIBC_BASELINE=2.34
MARKER_TEXT='lesto packaged install:'   # the first line of a unit written by `lesto service` (ADR-0013 section 4)
TESTED_LINUX='debian 12|ubuntu 24.04|rhel 9|rocky 9|almalinux 9|fedora'

# ------------------------------------------------------------------------------------------------ 2. shared helpers

say()  { printf '%s\n' "$*"; }
warn() { printf '%s\n' "$*" >&2; }
note() { printf 'note: %s\n' "$*"; }
die()  { local code=$1; shift; warn "$*"; exit "$code"; }   # die CODE MESSAGE

usage() {
    cat <<'EOF'
usage: sudo bash install.sh [options]

Installs Lesto from this unpacked folder as a system service (Linux: systemd), or upgrades or repairs an existing
install, and keeps your data. Run it with `bash`, from the unpacked folder, as root.

  --unattended        no prompts: the wizard reads --answers-file and the LESTO_SETUP_* variables (sudo -E, or
                      put them in the file); a missing or invalid answer is exit 2 naming the key
  --answers-file F    KEY=VALUE answers for the wizard (needs --unattended); mode 0600 if it holds a password
  --reconfigure       run the wizard again on an upgrade or a re-install (the first install always runs it)
  --yes               do not ask to confirm the plan
  --dry-run           print the plan (version comparison, paths, actions) and change nothing
  --help              this text

Exit codes: 0 done, 1 failed while acting (the message says what state the machine is in), 2 refused before
anything was changed. Settings after the install: /etc/lesto/config.env, then `sudo lesto service restart`.
EOF
}

# kv FILE KEY: the last KEY=VALUE of a config-style file, whitespace and quotes stripped. Data, never `source`d.
kv() {
    [ -r "$1" ] || return 0
    sed -n "s/^[[:space:]]*$2[[:space:]]*=[[:space:]]*//p" "$1" | tail -n 1 | sed "s/[[:space:]]*\$//; s/^[\"']//; s/[\"']\$//"
}

# ---- semver 2.0.0, pre-release aware (build metadata ignored)
semver_valid() { [[ $1 =~ ^[0-9]+\.[0-9]+\.[0-9]+(-[0-9A-Za-z.-]+)?(\+[0-9A-Za-z.-]+)?$ ]]; }

# semver_cmp A B: prints -1, 0 or 1
semver_cmp() {
    local a=${1%%+*} b=${2%%+*} apre="" bpre="" ac bc
    ac=${a%%-*}; bc=${b%%-*}
    case $a in *-*) apre=${a#*-} ;; esac
    case $b in *-*) bpre=${b#*-} ;; esac
    local a1 a2 a3 b1 b2 b3
    IFS=. read -r a1 a2 a3 <<EOF
$ac
EOF
    IFS=. read -r b1 b2 b3 <<EOF
$bc
EOF
    local x y
    for pair in "$a1 $b1" "$a2 $b2" "$a3 $b3"; do
        set -- $pair
        x=$((10#$1)); y=$((10#$2))
        if [ "$x" -lt "$y" ]; then echo -1; return; fi
        if [ "$x" -gt "$y" ]; then echo 1; return; fi
    done
    if [ -z "$apre" ] && [ -z "$bpre" ]; then echo 0; return; fi
    if [ -z "$apre" ]; then echo 1; return; fi     # 1.0.0 is newer than 1.0.0-rc.1
    if [ -z "$bpre" ]; then echo -1; return; fi
    local -a pa pb
    IFS=. read -ra pa <<EOF
$apre
EOF
    IFS=. read -ra pb <<EOF
$bpre
EOF
    local i=0 na=${#pa[@]} nb=${#pb[@]} ia ib
    while [ "$i" -lt "$na" ] && [ "$i" -lt "$nb" ]; do
        ia=${pa[$i]}; ib=${pb[$i]}
        if [[ $ia =~ ^[0-9]+$ ]] && [[ $ib =~ ^[0-9]+$ ]]; then
            if [ $((10#$ia)) -lt $((10#$ib)) ]; then echo -1; return; fi
            if [ $((10#$ia)) -gt $((10#$ib)) ]; then echo 1; return; fi
        elif [[ $ia =~ ^[0-9]+$ ]]; then echo -1; return     # numeric identifiers sort before alphanumeric ones
        elif [[ $ib =~ ^[0-9]+$ ]]; then echo 1; return
        else
            if [[ $ia < $ib ]]; then echo -1; return; fi
            if [[ $ia > $ib ]]; then echo 1; return; fi
        fi
        i=$((i + 1))
    done
    if [ "$na" -lt "$nb" ]; then echo -1; elif [ "$na" -gt "$nb" ]; then echo 1; else echo 0; fi
}

# ---- what the config says (grep-style reads of /etc/lesto/config.env)
cfg_port() { local p; p=$(kv "$CONFIG" LESTO_PORT); case $p in ''|*[!0-9]*) echo "$DEFAULT_PORT" ;; *) echo "$p" ;; esac; }
cfg_host() {
    local h; h=$(kv "$CONFIG" LESTO_HOST)
    case $h in ''|0.0.0.0|::) echo 127.0.0.1 ;; *) echo "$h" ;; esac
}
cfg_bind_all() {   # the wizard's "all": LESTO_ALLOW_REMOTE=1 (and LESTO_HOST=0.0.0.0)
    case $(kv "$CONFIG" LESTO_ALLOW_REMOTE) in 1|true|yes|on) return 0 ;; esac
    return 1
}
cfg_is_postgres() {
    case $(kv "$CONFIG" LESTO_DATABASE_URL) in postgres*) return 0 ;; esac
    return 1
}
health_url() { echo "http://$(cfg_host):$(cfg_port)$HEALTH_PATH"; }

# ---- the bundled interpreter, for the two tiny jobs that need one (a health probe and a port probe)
HEALTH_PY='
import json, sys, urllib.request
try:
    d = json.load(urllib.request.urlopen(sys.argv[1], timeout=3))
except Exception:
    sys.exit(1)
db = d.get("database") or {}
def t(v):
    return "none" if v is None else ("true" if v is True else ("false" if v is False else str(v)))
print(t(d.get("ok")), t(db.get("reachable")), t(db.get("schema_revision")), t(d.get("version")))
'
PORT_PY='
import socket, sys
s = socket.socket()
s.settimeout(1)
try:
    s.connect((sys.argv[1], int(sys.argv[2])))
except OSError:
    sys.exit(1)
sys.exit(0)
'

# The log file is the one thing install.sh creates INSIDE a directory the service account owns, so it is made
# without ever following a link (TKT-313): O_CREAT|O_EXCL|O_NOFOLLOW relative to the opened directory, then mode and
# owner set on the open descriptor (never by name), the owner being the directory's own. Exit 0: created, or a
# regular file was already there (left as it is); 3: something else has that name (a link, a directory, ...);
# 1: an error, printed.
LOGFILE_PY='
import os, stat, sys
directory, name = sys.argv[1], sys.argv[2]
try:
    dfd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o640, dir_fd=dfd)
    except FileExistsError:
        sys.exit(0 if stat.S_ISREG(os.lstat(name, dir_fd=dfd).st_mode) else 3)
    try:
        owner = os.fstat(dfd)
        os.fchmod(fd, 0o640)
        os.fchown(fd, owner.st_uid, owner.st_gid)
    except OSError:
        mine, now = os.fstat(fd), os.lstat(name, dir_fd=dfd)
        if (mine.st_dev, mine.st_ino) == (now.st_dev, now.st_ino):
            os.unlink(name, dir_fd=dfd)
        raise
    finally:
        os.close(fd)
except OSError as e:
    print(e, file=sys.stderr)
    sys.exit(1)
'

# health_probe: sets H_OK H_REACH H_REV H_VER; returns 1 when nothing answered 200 with JSON
H_OK=none H_REACH=none H_REV=none H_VER=none
health_probe() {
    local out
    H_OK=none; H_REACH=none; H_REV=none; H_VER=none
    out=$("$OPT/python/bin/python3" -I -c "$HEALTH_PY" "$(health_url)" 2>/dev/null) || return 1
    # shellcheck disable=SC2034
    read -r H_OK H_REACH H_REV H_VER <<EOF
$out
EOF
    return 0
}
# healthy: our version answers and either the board is ok or a PostgreSQL that cannot be reached is reported as such
health_is_up() {
    health_probe || return 1
    [ "$H_VER" = "$VERSION" ] || return 1
    [ "$H_OK" = true ] && return 0
    [ "$H_REACH" = false ] && return 0
    return 1
}
wait_healthy() {   # wait_healthy: up to HEALTH_WAIT seconds
    local i=0
    while [ "$i" -lt "$HEALTH_WAIT" ]; do
        if health_is_up; then return 0; fi
        sleep 1
        i=$((i + 1))
    done
    health_is_up
}
port_in_use() { "$OPT/python/bin/python3" -I -c "$PORT_PY" "$(cfg_host)" "$(cfg_port)" 2>/dev/null; }
wait_port_free() {
    local i=0
    while [ "$i" -lt "$STOP_WAIT" ]; do
        if ! port_in_use; then return 0; fi
        sleep 1
        i=$((i + 1))
    done
    ! port_in_use
}

# db_revision TREE: the schema revision `lesto db current` reports, as the service account; empty when unknown
db_revision() {
    "$1/bin/lesto" db current 2>/dev/null | sed -n 's/^revision:[[:space:]]*\([^[:space:]]*\).*/\1/p' | head -n 1
}

# ---- service control through `lesto service` (the marker guard lives there, ADR-0013 section 4)
service_running() { "$OPT/bin/lesto" service status 2>/dev/null | grep -q '): running$'; }

# ---- arguments
UNATTENDED=0 ANSWERS="" RECONFIGURE=0 ASSUME_YES=0 DRY_RUN=0
parse_args() {
    while [ $# -gt 0 ]; do
        case $1 in
            --unattended) UNATTENDED=1 ;;
            --answers-file) [ $# -ge 2 ] || die 2 "install.sh: --answers-file needs a file name"; ANSWERS=$2; shift ;;
            --answers-file=*) ANSWERS=${1#*=} ;;
            --reconfigure) RECONFIGURE=1 ;;
            --yes|-y) ASSUME_YES=1 ;;
            --dry-run) DRY_RUN=1 ;;
            --help|-h) usage; exit 0 ;;
            *) warn "install.sh: unknown option '$1'"; usage >&2; exit 2 ;;
        esac
        shift
    done
    if [ -n "$ANSWERS" ]; then
        [ "$UNATTENDED" = 1 ] || die 2 "install.sh: --answers-file needs --unattended"
        case $ANSWERS in /*) ;; *) ANSWERS=$ORIG_PWD/$ANSWERS ;; esac
        [ -r "$ANSWERS" ] || die 2 "install.sh: cannot read the answers file $ANSWERS"
    fi
}

# ---- reading the zip (build-info.env, VERSION)
load_zip() {
    local f
    for f in build-info.env VERSION bin/lesto python/bin/python3; do
        [ -e "$SRC/$f" ] || die 2 "install.sh: $SRC/$f is missing. Run install.sh from the folder the zip unpacked to (sudo bash install.sh)."
    done
    VERSION=$(tr -d '[:space:]' < "$SRC/VERSION")
    ZIP_OS=$(kv "$SRC/build-info.env" OS)
    ZIP_ARCH=$(kv "$SRC/build-info.env" ARCH)
    local bi_version; bi_version=$(kv "$SRC/build-info.env" VERSION)
    semver_valid "$VERSION" || die 2 "install.sh: VERSION '$VERSION' is not a version (x.y.z)"
    [ "$bi_version" = "$VERSION" ] || die 2 "install.sh: VERSION ($VERSION) and build-info.env ($bi_version) disagree: this zip is damaged, download it again."
    [ -n "$ZIP_OS" ] && [ -n "$ZIP_ARCH" ] || die 2 "install.sh: build-info.env has no OS or ARCH: this zip is damaged, download it again."
    GLIBC_MIN=$(kv "$SRC/build-info.env" MIN_GLIBC); GLIBC_MIN=${GLIBC_MIN:-$GLIBC_BASELINE}
    case $SRC in "$OPT"|"$OPT"/*|"$OPT_NEW"|"$OPT_NEW"/*|"$OPT_PREV"|"$OPT_PREV"/*)
        die 2 "install.sh: run it from the unpacked zip, not from the installed tree $OPT" ;;
    esac
}

host_os() {
    case $(uname -s) in
        Linux) echo linux ;;
        Darwin) echo macos ;;
        *) echo "$(uname -s)" ;;
    esac
}
host_arch() {
    case $(uname -m) in
        x86_64|amd64) echo x86_64 ;;
        aarch64|arm64) echo arm64 ;;
        *) echo "$(uname -m)" ;;
    esac
}

# ---- preflight, shared part: root, this zip is for this OS and CPU. Nothing is written.
preflight_common() {
    HOST_OS=$(host_os); HOST_ARCH=$(host_arch)
    if [ "$(id -u)" != 0 ]; then
        if [ "$DRY_RUN" = 1 ]; then
            NOT_ROOT=1
        else
            die 2 "install.sh: must run as root: sudo bash install.sh"
        fi
    fi
    if [ "$HOST_OS" != "$ZIP_OS" ] || [ "$HOST_ARCH" != "$ZIP_ARCH" ]; then
        case $HOST_OS in
            linux|macos)
                case $HOST_ARCH in
                    x86_64|arm64) die 2 "install.sh: this zip is for $ZIP_OS-$ZIP_ARCH; this machine is $HOST_OS-$HOST_ARCH; download lesto-$VERSION-$HOST_OS-$HOST_ARCH.zip" ;;
                esac ;;
        esac
        die 2 "install.sh: this zip is for $ZIP_OS-$ZIP_ARCH; this machine is $(uname -s) $(uname -m), which Lesto does not support (Linux and macOS on x86_64 or arm64)."
    fi
}

dispatch() { local fn=$1; shift; "os_${HOST_OS}_$fn" "$@"; }   # dispatch NAME ARGS: os_linux_NAME or os_macos_NAME

# ---- installed state: fresh / upgrade / repair, never a downgrade
INSTALLED="" MODE=""
classify() {
    INSTALLED=""
    # a run that died between the two renames of an earlier upgrade: the old tree is at $OPT_PREV, $OPT is gone.
    if [ ! -d "$OPT" ] && [ -d "$OPT_PREV" ]; then
        RECOVER_PREV=1
        INSTALLED=$(tr -d '[:space:]' < "$OPT_PREV/VERSION" 2>/dev/null)
    elif [ -d "$OPT" ]; then
        [ -r "$OPT/VERSION" ] || die 2 "install.sh: $OPT exists but has no readable VERSION file. Nothing was changed. If it is a broken Lesto tree, remove it (and run install.sh again); your data in $DATA_DIR is not in it."
        INSTALLED=$(tr -d '[:space:]' < "$OPT/VERSION")
    fi
    if [ -z "$INSTALLED" ]; then
        MODE=fresh; return
    fi
    semver_valid "$INSTALLED" || die 2 "install.sh: the installed version '$INSTALLED' ($OPT/VERSION) is not a version (x.y.z). Nothing was changed."
    case $(semver_cmp "$INSTALLED" "$VERSION") in
        -1) MODE=upgrade ;;
        0) MODE=repair ;;
        1) die 2 "install.sh: installed $INSTALLED, this zip is $VERSION: downgrades are not supported. To go back to $VERSION, reinstall $VERSION only after restoring the snapshot taken before the $INSTALLED migration (see INSTALL.md, Going back; the snapshots are in $DATA_DIR/backups, lesto restore lists them). Nothing was changed." ;;
    esac
}

wizard_wanted() {   # fresh install, --reconfigure, or an interrupted first install that never got its config
    [ "$MODE" = fresh ] || [ "$RECONFIGURE" = 1 ] || [ ! -f "$CONFIG" ]
}

setup_token_file() {   # where the first admin token goes in unattended mode
    local t=${LESTO_SETUP_TOKEN_FILE:-}
    if [ -z "$t" ] && [ -n "$ANSWERS" ]; then t=$(kv "$ANSWERS" LESTO_SETUP_TOKEN_FILE); fi
    echo "${t:-$ADMIN_TOKEN_DEFAULT}"
}

# ---- plan and confirmation
print_plan() {
    local wiz tok
    say "Lesto $VERSION: $MODE ($ZIP_OS-$ZIP_ARCH)"
    case $MODE in
        fresh)   say "  installed:   nothing: a fresh install" ;;
        upgrade) say "  installed:   $INSTALLED -> $VERSION: an upgrade (data and settings are kept)" ;;
        repair)  say "  installed:   $INSTALLED, the same version: the program tree is replaced; settings and data are untouched" ;;
    esac
    say "  program:     $OPT   (root-owned, read-only to the service)"
    say "  data:        $DATA_DIR   (owner $SERVICE_USER, mode 0750)"
    say "  settings:    $CONFIG"
    say "  log:         $LOG_DIR/server.log"
    say "  service:     $(dispatch service_file) as user $SERVICE_USER; command: $BIN_LINK"
    say "Actions, in order:"
    local n=1
    if [ "$MODE" != fresh ]; then
        say "  $n. stop the service and wait for its lock and port"; n=$((n + 1))
        if [ "$MODE" = upgrade ]; then
            if cfg_is_postgres; then
                say "  $n. PostgreSQL: no snapshot is taken here; take your own backup first (docs/operations/postgres.md)"
            else
                say "  $n. snapshot the database: lesto snapshot --reason preupgrade-$INSTALLED"
            fi
            n=$((n + 1))
        fi
    fi
    say "  $n. copy this folder to $OPT_NEW, check it runs, then swap it in with two renames"; n=$((n + 1))
    say "  $n. create the account $SERVICE_USER and the data, settings and log directories; link $BIN_LINK"; n=$((n + 1))
    if wizard_wanted; then
        if [ "$UNATTENDED" = 1 ]; then wiz="lesto setup --unattended${ANSWERS:+ (answers: $ANSWERS)}"; else wiz="the configuration wizard (lesto setup)"; fi
        say "  $n. $wiz"; n=$((n + 1))
    else
        say "  $n. keep the existing settings (add --reconfigure to run the wizard again)"; n=$((n + 1))
    fi
    say "  $n. lesto service install (writes the unit with its marker, enables and starts it)"; n=$((n + 1))
    say "  $n. wait up to ${HEALTH_WAIT}s for $(health_url) to answer"; n=$((n + 1))
    if wizard_wanted; then
        if [ "$UNATTENDED" = 1 ]; then tok="written to $(setup_token_file) (0600, root)"; else tok="printed once on this terminal"; fi
        say "  $n. if the wizard chose network 'all': create the first admin token ($tok)"; n=$((n + 1))
    fi
    if [ "$MODE" = upgrade ]; then
        say "  $n. if the new version is not healthy: roll back to $INSTALLED when no migration ran, else leave it and point at the snapshots"
    fi
}

confirm() {
    [ "$ASSUME_YES" = 1 ] || [ "$UNATTENDED" = 1 ] && return 0
    if [ ! -t 0 ]; then
        die 2 "install.sh: no terminal to ask on: add --yes (or --unattended) to go ahead. Nothing was changed."
    fi
    local reply
    printf 'Proceed? [Y/n] '
    read -r reply
    case $reply in ''|y|Y|yes|YES|Yes) return 0 ;; esac
    die 2 "install.sh: not confirmed. Nothing was changed."
}

# ---- one installer at a time
LOCK_HELD=0
take_lock() {
    mkdir -p "$(dirname "$INSTALL_LOCK")" 2>/dev/null
    if ! mkdir "$INSTALL_LOCK" 2>/dev/null; then
        local pid; pid=$(cat "$INSTALL_LOCK/pid" 2>/dev/null)
        if [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null; then
            die 2 "install.sh: another install.sh is running (pid $pid). Nothing was changed."
        fi
        rm -rf "$INSTALL_LOCK"
        mkdir "$INSTALL_LOCK" 2>/dev/null || die 2 "install.sh: cannot take the install lock $INSTALL_LOCK"
    fi
    echo $$ > "$INSTALL_LOCK/pid"
    LOCK_HELD=1
}
cleanup() { [ "$LOCK_HELD" = 1 ] && rm -rf "$INSTALL_LOCK"; }

# ---- the tree: copy, modes, self-test, swap
copy_tree() {
    rm -rf "$OPT_NEW"
    mkdir -p "$(dirname "$OPT_NEW")" || die 1 "install.sh: cannot create $(dirname "$OPT_NEW")"
    mkdir "$OPT_NEW" || die 1 "install.sh: cannot create $OPT_NEW"
    cp -RP "$SRC/." "$OPT_NEW/" || { rm -rf "$OPT_NEW"; return 1; }
    rm -f "$OPT_NEW/install.sh"   # it must be run from a zip of the version being installed (ADR-0013 section 6 step 6)
    # modes are set here, never trusted from the zip: directories 0755, files 0644, executables 0755
    find "$OPT_NEW" -type d -exec chmod 0755 {} + &&
    find "$OPT_NEW" -type f -exec chmod 0644 {} + || { rm -rf "$OPT_NEW"; return 1; }
    local x
    for x in bin/lesto uninstall.sh; do
        [ -f "$OPT_NEW/$x" ] && chmod 0755 "$OPT_NEW/$x"
    done
    if [ -d "$OPT_NEW/python/bin" ]; then
        find "$OPT_NEW/python/bin" -type f -exec chmod 0755 {} +
    fi
    chown -R root:"$(root_group)" "$OPT_NEW" || { rm -rf "$OPT_NEW"; return 1; }
}
root_group() { case $HOST_OS in macos) echo wheel ;; *) echo root ;; esac; }

selftest_tree() {   # the new tree runs, and says the version of this zip
    local got
    got=$("$OPT_NEW/bin/lesto" --version 2>&1) || { warn "self-test: $OPT_NEW/bin/lesto --version failed: $got"; return 1; }
    case $got in
        *"$VERSION"*) return 0 ;;
    esac
    warn "self-test: $OPT_NEW/bin/lesto --version says '$got', expected $VERSION"
    return 1
}

swap_tree() {   # two renames on one filesystem: the final path never holds a half-copied tree
    rm -rf "$OPT_PREV"
    if [ -d "$OPT" ]; then
        mv "$OPT" "$OPT_PREV" || return 1
    fi
    if ! mv "$OPT_NEW" "$OPT"; then
        [ -d "$OPT_PREV" ] && mv "$OPT_PREV" "$OPT"
        return 1
    fi
}

# ---- upgrade: stop, wait, snapshot (everything here leaves the old tree and the old service as they were on failure)
WAS_RUNNING=0 REV_BEFORE=""
resume_old_service() {
    if [ "$WAS_RUNNING" = 1 ] && [ -x "$OPT/bin/lesto" ]; then
        warn "starting the previous service again ..."
        "$OPT/bin/lesto" service start >&2 || warn "could not start it: sudo lesto service start"
    fi
}
stop_and_snapshot() {
    service_running && WAS_RUNNING=1
    say "stopping the service ..."
    if ! "$OPT/bin/lesto" service stop; then
        warn "install.sh: could not stop the service. Nothing was changed."
        return 1
    fi
    if ! wait_port_free; then
        warn "install.sh: $(cfg_host):$(cfg_port) is still in use ${STOP_WAIT}s after the stop. Nothing was changed."
        resume_old_service
        return 1
    fi
    REV_BEFORE=$(db_revision "$OPT")
    if [ "$MODE" != upgrade ]; then return 0; fi
    if cfg_is_postgres; then
        note "PostgreSQL: Lesto does not snapshot a server database. Take your own backup (pg_dump, your provider's snapshots) before relying on this upgrade: docs/operations/postgres.md"
        return 0
    fi
    if [ ! -f "$DATA_DIR/lesto.db" ]; then
        note "no database file at $DATA_DIR/lesto.db: no snapshot to take"
        return 0
    fi
    say "taking the pre-upgrade snapshot ..."
    if ! "$OPT/bin/lesto" snapshot --reason "preupgrade-$INSTALLED" --wait "$STOP_WAIT"; then
        warn "install.sh: the pre-upgrade snapshot failed; nothing was changed (the old version stays in place)."
        resume_old_service
        return 1
    fi
}

# ---- service account and directories: Linux and macOS differ (sections 3 and 4)

# ---- the wizard
WIZARD_RAN=0
run_wizard() {
    local rc
    say "running the configuration wizard ..."
    if [ "$UNATTENDED" = 1 ]; then
        if [ -n "$ANSWERS" ]; then
            "$OPT/bin/lesto" setup --unattended --answers-file "$ANSWERS"
        else
            "$OPT/bin/lesto" setup --unattended
        fi
    else
        "$OPT/bin/lesto" setup
    fi
    rc=$?
    WIZARD_RAN=1
    return "$rc"
}

# ---- failure of the new version to become healthy (step 12)
# Under systemd the journal has what the server could not put in server.log: a start that failed before the server
# opened the file, or a file it could not open (TKT-314).
journal_hint() {
    if [ "$HOST_OS" = linux ]; then echo " and 'sudo journalctl -u lesto -n 50'"; fi
}
rollback_or_report() {
    local rev_after
    warn ""
    warn "Lesto $VERSION did not become healthy within ${HEALTH_WAIT}s ($(health_url))."
    # never through a link: the directory belongs to the service account, and root would print any file (TKT-313)
    if [ ! -L "$LOG_DIR/server.log" ] && [ -f "$LOG_DIR/server.log" ] && [ -r "$LOG_DIR/server.log" ]; then
        warn "last lines of $LOG_DIR/server.log:"
        tail -n 15 "$LOG_DIR/server.log" 2>/dev/null | sed 's/^/    /' >&2
    fi
    if [ "$HOST_OS" = linux ]; then
        warn "What happened before the server opened that file is in the journal: sudo journalctl -u lesto -n 50"
    fi
    if [ "$MODE" != upgrade ] || [ ! -d "$OPT_PREV" ]; then
        warn "Nothing was rolled back (this was not an upgrade). Look at the log above, then: sudo lesto service restart"
        return 1
    fi
    "$OPT/bin/lesto" service stop >/dev/null 2>&1
    rev_after=$(db_revision "$OPT")
    if [ -n "$REV_BEFORE" ] && [ "$rev_after" = "$REV_BEFORE" ]; then
        warn "No migration ran (schema revision $REV_BEFORE is unchanged): rolling the program back to $INSTALLED ..."
        rm -rf "$OPT_FAILED"
        if mv "$OPT" "$OPT_FAILED" && mv "$OPT_PREV" "$OPT"; then
            rm -rf "$OPT_FAILED"
            "$OPT/bin/lesto" service install >/dev/null 2>&1 || "$OPT/bin/lesto" service start >/dev/null 2>&1
            if wait_healthy_old "$INSTALLED"; then
                warn "rolled back to $INSTALLED, which is running again. The failed $VERSION is gone; your data was not touched."
            else
                warn "rolled back to $INSTALLED, but it is not answering either: see $LOG_DIR/server.log$(journal_hint) and 'sudo lesto service status'."
            fi
            if [ "$HOST_OS" = linux ]; then
                warn "Security (TKT-314): the service file of $INSTALLED is back too. If $INSTALLED is 0.6.10 or older, systemd again opens server.log as root: keep, or add again, the drop-in that sends its output to the journal (docs/operating.md, section 3) until the upgrade succeeds."
            fi
        else
            warn "the rollback itself failed; the trees are at $OPT, $OPT_PREV and $OPT_FAILED: look at them before doing anything else."
        fi
    else
        warn "A migration ran or the schema revision is unknown (before: '${REV_BEFORE:-unknown}', now: '${rev_after:-unknown}'): the old program cannot serve the new schema, so it was NOT rolled back."
        warn "The new tree is left at $OPT with the service stopped; the previous program is at $OPT_PREV."
        warn "Snapshots (taken before the stop and before the migration) are in $DATA_DIR/backups: sudo lesto restore lists them."
        warn "See the log: $LOG_DIR/server.log$(journal_hint)"
    fi
    return 1
}
wait_healthy_old() {   # same probe, expecting the rolled-back version
    local saved=$VERSION rc
    VERSION=$1
    wait_healthy; rc=$?
    VERSION=$saved
    return "$rc"
}

# ---- the first admin token (step 10): only after the service is up, only when the bind is 'all'
TOKEN_PENDING_CMD="sudo lesto token create admin --scope admin --local"
step_token() {
    wizard_ran_bind_all || return 0
    if [ "$H_REACH" = false ]; then
        note "the PostgreSQL database is not reachable yet, so the first admin token could not be made. Once it is: $TOKEN_PENDING_CMD"
        return 0
    fi
    local secret rc tf
    if [ "$UNATTENDED" = 1 ]; then
        tf=$(setup_token_file)
        if [ -e "$tf" ]; then
            note "$tf already exists and was not overwritten. For another token: $TOKEN_PENDING_CMD"
            return 0
        fi
        if [ -L "$tf" ]; then   # a link that leads nowhere: -e is false, and a plain redirect would create its target
            warn "install.sh: $tf is a symbolic link that leads nowhere; no token was written through it. The install itself is done. Remove the link, then: $TOKEN_PENDING_CMD"
            return 1
        fi
        mkdir -p "$(dirname "$tf")" || { warn "install.sh: cannot create $(dirname "$tf")"; return 1; }
        # Created 0600 by root BEFORE the secret exists, so the token is never readable by anyone else; created
        # with noclobber (O_EXCL: a new file, never through a link, never over a file), and the secret goes to the
        # descriptor opened here, never to the name again (TKT-313). No chmod: it would follow a link.
        local made=0 old_umask
        rc=0
        old_umask=$(umask); umask 077; set -C
        {
            set +C; umask "$old_umask"; made=1
            chown -h root:"$(root_group)" "$tf" || rc=98
            if [ "$rc" != 98 ]; then
                # 9>&-: the command ends up running as the service account and must not inherit root's file
                secret=$("$OPT/bin/lesto" token create admin --scope admin --local 9>&-); rc=$?
                if [ "$rc" = 0 ] && [ -n "$secret" ]; then printf '%s\n' "$secret" >&9; fi
            fi
        } 9> "$tf"
        set +C; umask "$old_umask"
        if [ "$made" != 1 ]; then warn "install.sh: cannot create $tf"; return 1; fi
        if [ "$rc" = 98 ]; then rm -f "$tf"; warn "install.sh: cannot secure $tf"; return 1; fi
        if [ "$rc" != 0 ] || [ -z "$secret" ]; then
            rm -f "$tf"
            warn "install.sh: the admin token could not be created (exit $rc). The install itself is done. Create it with: $TOKEN_PENDING_CMD"
            return 1
        fi
        say "the first admin token (scope admin) was written to $tf (mode 0600, root only). Use it as LESTO_TOKEN."
    else
        secret=$("$OPT/bin/lesto" token create admin --scope admin --local); rc=$?
        if [ "$rc" != 0 ] || [ -z "$secret" ]; then
            warn "install.sh: the admin token could not be created (exit $rc). The install itself is done. Create it with: $TOKEN_PENDING_CMD"
            return 1
        fi
        say ""
        say "The first admin token (shown once, stored nowhere; keep it as LESTO_TOKEN):"
        say "    $secret"
        say ""
    fi
}
wizard_ran_bind_all() { [ "$WIZARD_RAN" = 1 ] && cfg_bind_all; }

# ---- the account, directories and command link (shared; the account itself is per OS)
make_dirs() {
    local grp; grp=$(service_group)
    mkdir -p "$CONF_DIR" "$DATA_DIR" "$LOG_DIR" || return 1
    chmod 0755 "$CONF_DIR" && chown root:"$(root_group)" "$CONF_DIR" || return 1
    chmod 0750 "$DATA_DIR" "$LOG_DIR" && chown "$SERVICE_USER:$grp" "$DATA_DIR" "$LOG_DIR" || return 1
    # The server opens its own log as the service account (TKT-314), and launchd opens it as that account too, so
    # nothing needs this file to exist. It is still made here, for the service account, and a link at its name is
    # still refused: cheap, and a link there is evidence the admin should see. From here on $LOG_DIR belongs to
    # the service account, so root follows no link in it (LOGFILE_PY above, TKT-313).
    local out rc
    out=$("$OPT/python/bin/python3" -I -c "$LOGFILE_PY" "$LOG_DIR" server.log 2>&1); rc=$?
    case $rc in
        0) return 0 ;;
        3) warn "install.sh: refusing: $(log_file_refusal)" ;;
        *) warn "install.sh: cannot create $LOG_DIR/server.log: $out" ;;
    esac
    return 1
}
# The log file must be a regular file or absent. A link there is refused, not replaced: only the service account
# (or root) can have put it in $LOG_DIR, Lesto never does, and removing it quietly would hide that from the admin.
log_file_is_wrong() {
    [ -L "$LOG_DIR/server.log" ] && return 0
    [ -e "$LOG_DIR/server.log" ] && [ ! -f "$LOG_DIR/server.log" ]
}
log_file_refusal() {
    local what="is not a regular file"
    [ -L "$LOG_DIR/server.log" ] && what="is a symbolic link"
    echo "$LOG_DIR/server.log $what. The installer creates this file and the service writes to it, and neither may do so through a link: only the service account '$SERVICE_USER' or root can have put it there, and Lesto never does. Look at it (ls -l $LOG_DIR/server.log), find out how it got there, remove it (rm $LOG_DIR/server.log), then run install.sh again."
}
guard_log_file() {   # before anything is changed; make_dirs checks again when it creates the file
    if log_file_is_wrong; then die 2 "install.sh: refusing: $(log_file_refusal) Nothing was changed."; fi
}
service_group() { echo "$SERVICE_USER"; }
link_command() {
    mkdir -p "$(dirname "$BIN_LINK")" || return 1
    if [ -L "$BIN_LINK" ] && [ "$(readlink "$BIN_LINK")" = "$OPT/bin/lesto" ]; then return 0; fi
    ln -sfn "$OPT/bin/lesto" "$BIN_LINK"
}

# -------------------------------------------------------------------------------------------------- 3. Linux section

os_linux_service_file() { echo "$SYSTEMD_ETC/lesto.service"; }

os_linux_preflight() {
    [ -d "$SYSTEMD_RUN" ] || die 2 "install.sh: this machine is not running systemd ($SYSTEMD_RUN is missing). Lesto's installer needs systemd to run the service."
    # the bundled Python runs here, from the unpacked folder (nothing quarantines a Linux download), or glibc is too old
    local out
    if ! out=$("$SRC/python/bin/python3" -I -c 'import sqlite3, ssl' 2>&1); then
        warn "install.sh: the bundled Python does not run on this machine:"
        warn "    $out"
        die 2 "Lesto's Linux build needs glibc $GLIBC_MIN or newer (Debian 12, Ubuntu 24.04, RHEL/Rocky/Alma 9, current Fedora). musl systems such as Alpine are not supported. Nothing was changed."
    fi
    if [ -r "$OS_RELEASE" ]; then
        local id ver pretty tested=0 entry
        # os-release is read in a subshell, from a path only known at run time ($OS_RELEASE; the tests point it
        # at a file of their own), so shellcheck has nothing to follow: source=/dev/null says so.
        # shellcheck source=/dev/null
        id=$( . "$OS_RELEASE" >/dev/null 2>&1; echo "${ID:-}" )
        # shellcheck source=/dev/null
        ver=$( . "$OS_RELEASE" >/dev/null 2>&1; echo "${VERSION_ID:-}" )
        # shellcheck source=/dev/null
        pretty=$( . "$OS_RELEASE" >/dev/null 2>&1; echo "${PRETTY_NAME:-$id $ver}" )
        local IFS='|'
        for entry in $TESTED_LINUX; do
            case $entry in
                *" "*) [ "$id $ver" = "$entry" ] || [ "$id ${ver%%.*}" = "$entry" ] && tested=1 ;;
                *) [ "$id" = "$entry" ] && tested=1 ;;
            esac
        done
        [ "$tested" = 1 ] || note "$pretty is outside the tested list (Debian 12, Ubuntu 24.04, RHEL/Rocky/Alma 9, current Fedora); going on, with systemd and glibc present."
    fi
}

os_linux_guards() {
    # a checkout-run Lesto (bin/install-service) never shares a machine with a packaged install (TKT-5, TKT-176)
    local f found=""
    local n
    for n in lesto-checkout.service baton.service; do
        for f in "$SYSTEMD_ETC/$n" "$SYSTEMD_LIB/$n" "$ROOT_HOME/.config/systemd/user/$n" \
                 "$HOMES"/*/.config/systemd/user/"$n"; do
            [ -e "$f" ] && found="$found $f"
        done
    done
    if [ -n "$found" ]; then
        die 2 "install.sh: refusing: a checkout-run Lesto is installed as a service on this machine:$found
A packaged install and a checkout service must not share a machine (two servers would split the tickets between two databases). Remove the checkout service first (bin/install-service --uninstall, from its checkout), then run install.sh again. Nothing was changed."
    fi
    local unit=$SYSTEMD_ETC/lesto.service
    if [ -e "$unit" ] || [ -L "$unit" ]; then
        if ! head -n 1 "$unit" 2>/dev/null | grep -q "^# $MARKER_TEXT"; then
            die 2 "install.sh: refusing: $unit exists but was not written by lesto service (its first line has no '$MARKER_TEXT' marker). It is left as it is. Look at it, and remove it yourself if it should go, then run install.sh again. Nothing was changed."
        fi
    fi
    if [ -e "$BIN_LINK" ] && [ ! -L "$BIN_LINK" ]; then
        die 2 "install.sh: refusing: $BIN_LINK exists and is a regular file, not a link to $OPT/bin/lesto. Move it away (it may be another install of Lesto), then run install.sh again. Nothing was changed."
    fi
}

os_linux_account() {
    local nologin
    if getent passwd "$SERVICE_USER" >/dev/null 2>&1; then
        return 0
    fi
    nologin=$(command -v nologin 2>/dev/null)
    [ -n "$nologin" ] || { [ -x /usr/sbin/nologin ] && nologin=/usr/sbin/nologin; }
    [ -n "$nologin" ] || nologin=/sbin/nologin
    getent group "$SERVICE_USER" >/dev/null 2>&1 || groupadd --system "$SERVICE_USER" || return 1
    useradd --system --gid "$SERVICE_USER" --home-dir "$DATA_DIR" --no-create-home --shell "$nologin" \
        --comment "Lesto ticket tracker" "$SERVICE_USER"
}

# -------------------------------------------------------------------------------------------------- 4. macOS section
# STUBS. TKT-199 fills these in (dscl account in the 300-499 range, /Library paths, quarantine strip, codesign check,
# launchd through `lesto service`, MIN_OS). The shared steps above already call them through dispatch.

macos_not_implemented() { die 2 "install.sh: the macOS installer is not implemented in this ticket (TKT-199 adds it). Nothing was changed."; }
os_macos_service_file() { echo "/Library/LaunchDaemons/com.lesto.server.plist"; }
os_macos_preflight()    { macos_not_implemented; }
os_macos_guards()       { macos_not_implemented; }
os_macos_account()      { macos_not_implemented; }

# ------------------------------------------------------------------------------------------------------- 5. main

main() {
    ORIG_PWD=$PWD
    SRC=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd) || die 2 "install.sh: cannot find its own folder"
    NOT_ROOT=0 RECOVER_PREV=0
    parse_args "$@"
    load_zip
    preflight_common
    dispatch preflight
    dispatch guards
    guard_log_file
    classify
    [ "$NOT_ROOT" = 1 ] && note "not root: a real run would refuse. This is only the plan."
    print_plan
    if [ "$DRY_RUN" = 1 ]; then
        say ""
        say "dry run: nothing was changed."
        exit 0
    fi
    confirm
    trap cleanup EXIT
    take_lock

    if [ "$RECOVER_PREV" = 1 ]; then
        note "an earlier upgrade stopped between its two renames: putting $INSTALLED back at $OPT first"
        mv "$OPT_PREV" "$OPT" || die 1 "install.sh: cannot move $OPT_PREV back to $OPT"
    fi

    # -- step 5: stop and snapshot (not on a fresh install)
    if [ "$MODE" != fresh ]; then
        stop_and_snapshot || exit 1
    fi

    # -- step 6: the tree
    say "copying the program to $OPT_NEW ..."
    if ! copy_tree; then
        warn "install.sh: could not copy the program to $OPT_NEW (disk full?). The previous install is unchanged."
        resume_old_service
        exit 1
    fi
    if ! selftest_tree; then
        rm -rf "$OPT_NEW"
        warn "install.sh: the new program does not run on this machine; it was removed. The previous install is unchanged."
        resume_old_service
        exit 1
    fi
    if ! swap_tree; then
        rm -rf "$OPT_NEW"
        warn "install.sh: could not swap the new program in; the previous install is unchanged."
        resume_old_service
        exit 1
    fi
    say "installed the program tree at $OPT"

    # -- step 7: account, directories, command
    dispatch account || die 1 "install.sh: could not create the account '$SERVICE_USER'. The program is installed at $OPT; fix the cause and run install.sh again (it resumes here)."
    make_dirs || die 1 "install.sh: could not create the directories ($CONF_DIR, $DATA_DIR, $LOG_DIR) and the log file. The program is installed at $OPT and no service was started. Run install.sh again once fixed."
    link_command || die 1 "install.sh: could not link $BIN_LINK. Run install.sh again once fixed."

    # -- step 8: the wizard (fresh install, --reconfigure, or a first install that never got its config)
    local rc
    if wizard_wanted; then
        run_wizard
        rc=$?
        if [ "$rc" != 0 ]; then
            warn ""
            warn "install.sh: the wizard ended with exit $rc; the settings were not changed and NO service was started."
            if [ "$MODE" = fresh ]; then
                warn "The program is in place at $OPT. Run install.sh again to resume at the wizard."
            else
                warn "The new program ($VERSION) is in place and the service is stopped. Run install.sh again (it resumes at the wizard), or run the new version on the previous settings with: sudo lesto service start"
            fi
            exit "$rc"
        fi
    fi

    # -- step 9: the service and the health wait
    say "installing the service ..."
    "$OPT/bin/lesto" service install
    rc=$?
    if [ "$rc" != 0 ]; then
        warn "install.sh: lesto service install failed (exit $rc); the settings and the program are in place. Fix the cause and run install.sh again."
        exit "$rc"
    fi
    say "waiting up to ${HEALTH_WAIT}s for $(health_url) ..."
    if ! wait_healthy; then
        rollback_or_report
        exit 1
    fi
    if [ "$H_REACH" = false ]; then
        note "Lesto is running, but its PostgreSQL database is not reachable yet (health says reachable: false). Check the host, user and password in $CONFIG and the database; the board comes up by itself once it answers."
    fi

    # -- step 10: the first admin token
    local token_rc=0
    step_token || token_rc=1

    # -- step 11: finish
    if [ "$MODE" = upgrade ] || [ -d "$OPT_PREV" ]; then rm -rf "$OPT_PREV"; fi
    local url
    url="http://$(cfg_host):$(cfg_port)/"
    say ""
    case $MODE in
        fresh) say "Lesto $VERSION is installed and running." ;;
        upgrade) say "Lesto is upgraded from $INSTALLED to $VERSION and running." ;;
        repair) say "Lesto $VERSION is re-installed and running." ;;
    esac
    say "  board:    $url"
    say "  data:     $DATA_DIR   (snapshots in $DATA_DIR/backups)"
    say "  settings: $CONFIG   (edit, then: sudo lesto service restart)"
    say "  log:      $LOG_DIR/server.log"
    say "  command:  lesto board <KEY>   (lesto --help)"
    say "  agents:   claude mcp add --scope user lesto -- $BIN_LINK mcp"
    [ "$token_rc" = 0 ] || exit 1
    exit 0
}

# run only when executed (bash install.sh), not when sourced: the tests source it to check the helpers
if [ "${BASH_SOURCE[0]}" = "$0" ]; then
    main "$@"
fi
