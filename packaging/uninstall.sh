#!/bin/bash
# uninstall.sh: remove a packaged Lesto from this machine (ADR-0013 section 7; TKT-201 Linux, TKT-202 macOS).
#
#   sudo bash /opt/lesto/uninstall.sh [--purge] [--yes] [--dry-run] [--help]
#
# The same file is in the zip and in the installed tree. Run it with `bash`, as root. It copies itself to a temp
# file and runs from there, so removing /opt/lesto cannot pull the script from under itself.
#
# Default: stop the service (the server takes its shutdown snapshot and releases its lock), remove the service
# file and the program files; KEEP the tickets (/var/lib/lesto), the settings (/etc/lesto), the logs and the
# service account, so a later install.sh finds them again. --purge removes those too, after a summary and a `yes`
# (or --yes). With PostgreSQL it never touches the remote database; it only prints what the operator may run.
#
# Idempotent and tolerant: a stopped or broken service, a missing tree, a half-done earlier run are each skipped
# when there is nothing to do; a second run says "nothing to do" and exits 0.
#
# Exit codes: 0 done (or nothing to do); 1 failed while acting; 2 refused before anything was changed.

export LC_ALL=C
set -u
umask 022

# ------------------------------------------------------------------------------------------------ fixed paths
# BEGIN FIXED PATHS
OPT=/opt/lesto
OPT_NEW=/opt/lesto.new
OPT_PREV=/opt/lesto.prev
OPT_FAILED=/opt/lesto.failed
CONF_DIR=/etc/lesto
CONFIG=/etc/lesto/config.env
DATA_DIR=/var/lib/lesto
LOG_DIR=/var/log/lesto
BIN_LINK=/usr/local/bin/lesto
SYSTEMD_ETC=/etc/systemd/system
INSTALL_LOCK=/run/lesto-install.lock
STOP_WAIT=60
# END FIXED PATHS

SERVICE_USER=lesto
DEFAULT_PORT=7654
MARKER_TEXT='lesto packaged install:'

say()  { printf '%s\n' "$*"; }
warn() { printf '%s\n' "$*" >&2; }
die()  { local code=$1; shift; warn "$*"; exit "$code"; }

usage() {
    cat <<'EOF'
usage: sudo bash uninstall.sh [options]

Removes the Lesto service and its program files (/opt/lesto). Your tickets (/var/lib/lesto), the settings
(/etc/lesto), the logs and the service account are KEPT, so a later install.sh finds them again.

  --purge     also delete the tickets, the settings (with db-password), the logs and the service account; asks
              for `yes` after showing what will go. With PostgreSQL the remote database is never touched.
  --yes       do not ask (for --purge in scripts)
  --dry-run   print what would be done and change nothing
  --help      this text

Exit codes: 0 done (or nothing to do), 1 failed while acting, 2 refused before anything was changed.
EOF
}

kv() {
    [ -r "$1" ] || return 0
    sed -n "s/^[[:space:]]*$2[[:space:]]*=[[:space:]]*//p" "$1" | tail -n 1 | sed "s/[[:space:]]*\$//; s/^[\"']//; s/[\"']\$//"
}
cfg_port() { local p; p=$(kv "$CONFIG" LESTO_PORT); case $p in ''|*[!0-9]*) echo "$DEFAULT_PORT" ;; *) echo "$p" ;; esac; }
cfg_host() {
    local h; h=$(kv "$CONFIG" LESTO_HOST)
    case $h in ''|0.0.0.0|::) echo 127.0.0.1 ;; *) echo "$h" ;; esac
}
db_url() { case $(kv "$CONFIG" LESTO_DATABASE_URL) in postgres*) kv "$CONFIG" LESTO_DATABASE_URL ;; esac; }

port_in_use() { ( exec 3<>"/dev/tcp/$(cfg_host)/$(cfg_port)" ) 2>/dev/null; }
wait_port_free() {
    local i=0
    while [ "$i" -lt "$STOP_WAIT" ]; do
        port_in_use || return 0
        sleep 1
        i=$((i + 1))
    done
    ! port_in_use
}

unit_file() { echo "$SYSTEMD_ETC/lesto.service"; }
# BEGIN ROUTE CHECK
# Which install owns the service file (TKT-333; ADR-0013, amendment of 2026-12-28: the zip route and the pip route
# never share a machine, and neither rewrites or removes the other's unit). `lesto service` writes
# `# lesto packaged install: <prefix> (written by ...)` as the unit's first line; the words alone say nothing, the
# path after them names the owner. Only this root-owned file is read: nothing under the data, settings or log
# directories decides. Deny by default: only the exact zip line is "zip", so a forged line can only cause a refusal.
# This block is the same text in install.sh and uninstall.sh (a test compares them).
unit_first_line() {
    local line=""
    [ -f "$1" ] && [ -r "$1" ] && IFS= read -r line < "$1" 2>/dev/null
    printf '%s' "$line"
}
unit_route() {   # zip | venv (a marker with another path) | foreign (no marker) | none (no file)
    local unit=$SYSTEMD_ETC/lesto.service
    if [ ! -e "$unit" ] && [ ! -L "$unit" ]; then echo none; return 0; fi
    # a link is never ours, whatever its target says: `lesto service` writes a regular file, and a link (systemctl
    # link, a packaging script) may lead to a file that someone other than root can write
    if [ -L "$unit" ]; then echo foreign; return 0; fi
    case $(unit_first_line "$unit") in
        "# $MARKER_TEXT $OPT"|"# $MARKER_TEXT $OPT "*) echo zip ;;
        "# $MARKER_TEXT /"*) echo venv ;;
        *) echo foreign ;;
    esac
}
unit_prefix() {   # the path in the marker: up to the first space, as lesto/service.py reads it
    local rest
    rest=$(unit_first_line "$SYSTEMD_ETC/lesto.service")
    rest=${rest#"# $MARKER_TEXT "}
    printf '%s' "${rest%% *}"
}
# a path from a file is printed only when it is made of the characters `lesto service` accepts in a prefix
# (SAFE_PREFIX in lesto/layout.py: letters, digits and / . _ + -); anything else never reaches the terminal
path_is_plain() { case $1 in ''|*[!A-Za-z0-9/._+-]*) return 1 ;; esac; return 0; }
shown_path() { if path_is_plain "$1"; then printf '%s' "$1"; else printf 'an unreadable path'; fi; }
# END ROUTE CHECK
unit_is_ours() { [ "$(unit_route)" = zip ]; }   # the zip install's unit, by its whole marker line: never a venv's
indent() { sed 's/^/  /'; }
# the link install.sh makes: a symlink into /opt/lesto. Anything else at that path is not ours and is never removed.
link_is_ours() {
    [ -L "$BIN_LINK" ] || return 1
    case $(readlink "$BIN_LINK") in "$OPT"|"$OPT"/*) return 0 ;; esac
    return 1
}
have_account() { getent passwd "$SERVICE_USER" >/dev/null 2>&1 || getent group "$SERVICE_USER" >/dev/null 2>&1; }
exists() { [ -e "$1" ] || [ -L "$1" ]; }

# the program side: what a plain uninstall removes
program_leftovers() {
    local p
    for p in "$OPT" "$OPT_NEW" "$OPT_PREV" "$OPT_FAILED"; do exists "$p" && echo "$p"; done
    link_is_ours && echo "$BIN_LINK"
    unit_is_ours && unit_file
    return 0
}
# the data side: what --purge adds
data_leftovers() {
    local p
    for p in "$DATA_DIR" "$CONF_DIR" "$LOG_DIR"; do exists "$p" && echo "$p"; done
    have_account && echo "the account and group '$SERVICE_USER'"
    return 0
}

# ---- pieces
stop_service() {
    local ok=0
    if [ -x "$OPT/bin/lesto" ]; then
        say "stopping the service (the server takes its shutdown snapshot) ..."
        "$OPT/bin/lesto" service stop >/dev/null 2>&1 && ok=1
        if "$OPT/bin/lesto" service uninstall >/dev/null 2>&1; then ok=1; else
            warn "note: 'lesto service uninstall' did not succeed; removing the service file directly."
        fi
    fi
    if unit_is_ours; then   # the tree is missing or broken, or the program refused: do it by hand, marker-guarded
        if command -v systemctl >/dev/null 2>&1; then
            systemctl stop lesto.service >/dev/null 2>&1
            systemctl disable lesto.service >/dev/null 2>&1
        fi
        rm -f "$(unit_file)" || return 1
        command -v systemctl >/dev/null 2>&1 && systemctl daemon-reload >/dev/null 2>&1
        ok=1
    fi
    [ "$ok" = 1 ] && say "service stopped and its unit file removed."
    return 0
}

remove_program() {
    local p
    for p in "$OPT" "$OPT_NEW" "$OPT_PREV" "$OPT_FAILED"; do
        if exists "$p"; then rm -rf "$p" || return 1; say "removed $p"; fi
    done
    if link_is_ours; then
        rm -f "$BIN_LINK" || return 1
        say "removed $BIN_LINK"
    fi
}

remove_data() {
    local p
    for p in "$DATA_DIR" "$CONF_DIR" "$LOG_DIR"; do
        case $p in ''|/) die 1 "uninstall.sh: refusing to remove '$p'" ;; esac
        if exists "$p"; then rm -rf "$p" || return 1; say "removed $p"; fi
    done
    if getent passwd "$SERVICE_USER" >/dev/null 2>&1; then
        userdel "$SERVICE_USER" >/dev/null 2>&1 || warn "note: could not remove the account '$SERVICE_USER'; remove it by hand (userdel $SERVICE_USER)."
    fi
    if getent group "$SERVICE_USER" >/dev/null 2>&1; then
        groupdel "$SERVICE_USER" >/dev/null 2>&1 || warn "note: could not remove the group '$SERVICE_USER'; remove it by hand (groupdel $SERVICE_USER)."
    fi
    say "removed the account and group '$SERVICE_USER'"
}

postgres_note() {   # prints, never runs
    local url=$1 rest db user
    rest=${url#*://}
    user=${rest%%[:@]*}
    db=${rest##*/}; db=${db%%\?*}
    say ""
    say "PostgreSQL: the database behind this install was NOT touched. Your tickets are still there. If you want it"
    say "gone too, run these yourself on the database server (as a PostgreSQL superuser):"
    say "    DROP DATABASE \"${db:-lesto}\";"
    say "    DROP ROLE \"${user:-lesto}\";"
}

# ---- main
PURGE=0 YES=0 DRY=0 STAGE2=0 SELF=""
while [ $# -gt 0 ]; do
    case $1 in
        --purge) PURGE=1 ;;
        --yes) YES=1 ;;
        --dry-run) DRY=1 ;;
        --help|-h) usage; exit 0 ;;
        --stage2) STAGE2=1 ;;   # internal: the re-executed copy (its temp path is $0)
        --self) [ $# -ge 2 ] || die 2 "uninstall.sh: --self needs a path"; SELF=$2; shift ;;   # internal: only printed
        *) warn "uninstall.sh: unknown option: $1"; usage >&2; exit 2 ;;
    esac
    shift
done

if [ "$STAGE2" = 0 ]; then
    [ "$(uname -s)" = Linux ] || die 2 "uninstall.sh: this is the Linux uninstaller; the macOS one is TKT-202. Nothing was changed."
    [ "$(id -u)" = 0 ] || die 2 "uninstall.sh: run it as root: sudo bash $0. Nothing was changed."
    TMP=$(mktemp "${TMPDIR:-/tmp}/lesto-uninstall.XXXXXX") || die 2 "uninstall.sh: cannot make a temp file. Nothing was changed."
    cp "$0" "$TMP" || { rm -f "$TMP"; die 2 "uninstall.sh: cannot copy itself to $TMP. Nothing was changed."; }
    # where this script was started from: the re-executed copy only prints it, in the steps of a refusal
    SELF=$(cd "$(dirname "$0")" 2>/dev/null && pwd)/$(basename "$0")
    args=(--self "$SELF")
    [ "$PURGE" = 1 ] && args+=(--purge)
    [ "$YES" = 1 ] && args+=(--yes)
    [ "$DRY" = 1 ] && args+=(--dry-run)
    exec bash "$TMP" --stage2 "${args[@]+"${args[@]}"}"
fi
trap 'rm -f "$0"' EXIT   # the temp copy

if [ -d "$INSTALL_LOCK" ] || [ -e "$INSTALL_LOCK" ]; then
    die 2 "uninstall.sh: an install.sh run is in progress ($INSTALL_LOCK). Wait for it. Nothing was changed."
fi

# what is at $BIN_LINK when it is not this install's link: "a link to X", "a directory", "a file"; and how to clear it
foreign_command() {
    if [ -L "$BIN_LINK" ]; then echo "a link to $(shown_path "$(readlink "$BIN_LINK" 2>/dev/null)")"
    elif [ -d "$BIN_LINK" ]; then echo "a directory"
    else echo "a file"; fi
}
# The steps of a refusal are printed so that each line can be pasted into a shell as it is (TKT-338): a command line
# holds the command and nothing else, and what it is for stands on the line above it, after a `#`. Those `#` lines
# carry no character a shell acts on (no brackets, quotes or semicolons), for a shell without interactive comments.
# a name next to $BIN_LINK that nothing has: `mv` onto an existing file would replace it, into a directory nest in it
free_old_name() {
    local name=$BIN_LINK.old i=1
    while exists "$name"; do name=$BIN_LINK.old.$i; i=$((i + 1)); done
    printf '%s' "$name"
}
clear_command() { if [ -d "$BIN_LINK" ] && [ ! -L "$BIN_LINK" ]; then echo "sudo mv $BIN_LINK $(free_old_name)"; else echo "sudo rm $BIN_LINK"; fi; }
clear_note() { if [ -d "$BIN_LINK" ] && [ ! -L "$BIN_LINK" ]; then echo "move it away"; else echo "remove it"; fi; }
purge_again() {   # this run again, as a line to paste: --purge, and --yes or --dry-run when they were given
    local cmd="sudo bash uninstall.sh"
    case $SELF in /*) if path_is_plain "$SELF"; then cmd="sudo bash $SELF"; fi ;; esac   # a full path, or the bare name
    cmd="$cmd --purge"
    [ "$YES" = 1 ] && cmd="$cmd --yes"
    [ "$DRY" = 1 ] && cmd="$cmd --dry-run"
    echo "$cmd"
}

# a service installed from a pip virtual environment is not this script's to remove, and its data is not this
# script's to purge (TKT-333): refused here, before the summary, the stop and any removal
if [ "$(unit_route)" = venv ]; then
    VENV_PREFIX=$(unit_prefix)
    VENV_NOTE=""
    if path_is_plain "$VENV_PREFIX"; then
        VENV_REMOVE="sudo $VENV_PREFIX/bin/lesto service uninstall"
    else
        VENV_REMOVE="sudo lesto service uninstall"
        VENV_NOTE=", using the lesto command of that environment, whose path cannot be printed here"
    fi
    VENV_NEXT="To remove that service, run this$VENV_NOTE (the data in $DATA_DIR and $CONF_DIR stays):
  $VENV_REMOVE
If files of a zip install are here too ($OPT), run uninstall.sh again after that."
    if [ "$PURGE" = 1 ]; then   # the whole sequence at once: service uninstall leaves that install's command behind
        VENV_NEXT="To delete everything of Lesto on this machine, data included, run these in this order:
  # 1. remove that service$VENV_NOTE
  $VENV_REMOVE"
        VENV_N=2
        if exists "$BIN_LINK" && ! link_is_ours; then
            VENV_NEXT="$VENV_NEXT
  # 2. $(clear_note): $(foreign_command), the command of that install, which service uninstall leaves behind
  $(clear_command)"
            VENV_N=3
        fi
        VENV_NEXT="$VENV_NEXT
  # $VENV_N. this uninstaller again
  $(purge_again)"
    fi
    die 2 "uninstall.sh: refusing: this machine's Lesto service was installed from a pip virtual environment ($(shown_path "$VENV_PREFIX")), not by install.sh. uninstall.sh removes the zip install only: that service, its service file $(unit_file) and the data are left alone.
$VENV_NEXT
Nothing was changed."
fi

# --purge deletes the data for good. Something at $BIN_LINK that is not this install's command may be the only trace
# of another install that uses the same data: a pip venv whose unit was removed with `lesto service uninstall`, which
# promised to keep it (TKT-333). Refused before the summary. A plain uninstall leaves that path alone and goes on.
if [ "$PURGE" = 1 ] && exists "$BIN_LINK" && ! link_is_ours; then
    die 2 "uninstall.sh --purge: refusing: $BIN_LINK is $(foreign_command), not a link to $OPT/bin/lesto: another Lesto install may own the data in $DATA_DIR.
To delete the data anyway, run these in this order:
  # 1. look at what is there, and check that no other Lesto install uses the data: a pip virtual environment keeps its tickets in $DATA_DIR too
  ls -ld $BIN_LINK
  # 2. $(clear_note)
  $(clear_command)
  # 3. this uninstaller again
  $(purge_again)
To remove only the zip install's program and keep the data: run uninstall.sh without --purge.
Nothing was changed."
fi

PROG=$(program_leftovers)
DATA=$(data_leftovers)
PG=$(db_url)

if [ -z "$PROG" ] && { [ "$PURGE" = 0 ] || [ -z "$DATA" ]; }; then
    say "nothing to do: Lesto is not installed (no program files, no service)."
    if [ "$PURGE" = 0 ] && [ -n "$DATA" ]; then
        say "kept from an earlier install: your tickets in $DATA_DIR, the settings in $CONF_DIR, the logs in $LOG_DIR."
        say "To remove everything: sudo bash uninstall.sh --purge"
    fi
    exit 0
fi

if exists "$BIN_LINK" && ! link_is_ours; then
    say "note: $BIN_LINK is not a link into $OPT; it is not ours and is left alone."
fi
say "uninstall.sh will remove:"
if [ -n "$PROG" ]; then printf '%s\n' "$PROG" | indent; else say "  (no program files left)"; fi
if [ "$PURGE" = 1 ]; then
    say "and, because of --purge, DELETE FOR GOOD:"
    if [ -n "$DATA" ]; then printf '%s\n' "$DATA" | indent; else say "  (no data left)"; fi
else
    say "and KEEP: your tickets in $DATA_DIR, the settings in $CONF_DIR, the logs in $LOG_DIR, the account '$SERVICE_USER'."
fi
[ -n "$PG" ] && [ "$PURGE" = 1 ] && say "(PostgreSQL: the remote database is never touched.)"

if [ "$DRY" = 1 ]; then
    say "--dry-run: nothing was changed."
    exit 0
fi

if [ "$PURGE" = 1 ] && [ "$YES" = 0 ]; then
    [ -t 0 ] || die 2 "uninstall.sh: --purge deletes your tickets; no terminal to ask on: add --yes to go ahead. Nothing was changed."
    printf 'Type yes to delete all of this: '
    read -r reply
    [ "$reply" = yes ] || die 2 "uninstall.sh: not confirmed. Nothing was changed."
fi

if [ -n "$PROG" ]; then
    stop_service || die 1 "uninstall.sh: could not remove the service file $(unit_file). Nothing else was changed."
    if ! wait_port_free; then
        die 1 "uninstall.sh: something still listens on port $(cfg_port) after the service was stopped; the program files were left in place. Stop it, then run uninstall.sh again."
    fi
    remove_program || die 1 "uninstall.sh: could not remove the program files; run uninstall.sh again."
fi
if [ "$PURGE" = 1 ]; then
    remove_data || die 1 "uninstall.sh: could not remove all the data; run uninstall.sh --purge again."
    [ -n "$PG" ] && postgres_note "$PG"
    say "Lesto is removed, with its data."
else
    say ""
    say "Lesto is removed. kept: your tickets in $DATA_DIR, the settings in $CONF_DIR, the logs in $LOG_DIR."
    say "A later install.sh finds them again. To remove everything: sudo bash uninstall.sh --purge"
fi
exit 0
