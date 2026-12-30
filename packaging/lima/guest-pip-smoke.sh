#!/bin/bash
# guest-pip-smoke.sh: the "server from pip" route (TKT-310) inside a THROWAWAY Linux VM, as root.
#
#   sudo bash guest-pip-smoke.sh /tmp/lesto-X.Y.Z-py3-none-any.whl [/tmp/lesto-PREVIOUS-py3-none-any.whl] [ZIPDIR]
#
# ZIPDIR (optional, TKT-333) is an unpacked release zip of this machine's architecture (the folder that holds
# install.sh). With it, steps 9, 11 and 12 run the zip's install.sh and uninstall.sh over the venv install and expect a
# refusal that changes nothing, and step 13 finishes the move to the zip the refusal describes. A second argument that is a directory is taken as ZIPDIR (no previous wheel).
# Steps 9 and 11 ran clean on Debian 12 and Ubuntu 24.04 at 5ceb579 (TKT-333). WRITTEN ON macOS AFTER THAT RUN AND
# NEVER RUN: in step 9 the three `says` lines about the numbered steps, in step 11 the --purge and plain uninstall.sh
# checks, and all of steps 12 and 13. Expect to fix those on their first run.
#
# STATUS: WRITTEN, NEVER RUN. TKT-310 was built on macOS, where none of this can run; the first run is TKT-298's
# (Debian 12 and Ubuntu 24.04). Expect to fix this script on that first run, and say so in the ticket. It is not
# wired into bin/lima-matrix: copy it and the wheel(s) into the VM with `limactl copy` and run it by hand.
#
# It follows docs/operating.md, "Server from pip", with a local wheel in place of PyPI (the dependencies still come
# from PyPI: the VM needs the network), then tries the installs that must be refused. Every verdict is one line
# `RESULT <step> PASS|FAIL <detail>`, as in guest-smoke.sh. It refuses to start on a machine that already has any
# part of a Lesto install: it creates an account and writes under /etc, /opt and /var, so never run it on a machine
# you keep.
export LC_ALL=C
set -u

WHEEL=${1:-}
PREVIOUS=${2:-}
ZIPDIR=${3:-}
if [ -d "$PREVIOUS" ]; then ZIPDIR=$PREVIOUS; PREVIOUS=""; fi
VENV=/opt/lesto-venv
LINK=/usr/local/bin/lesto
CONFIG=/etc/lesto/config.env
DATA_DIR=/var/lib/lesto
LOG_DIR=/var/log/lesto
UNIT_FILE=/etc/systemd/system/lesto.service
OTHER=lesto-smoke-user            # an ordinary account, for the installs that must be refused
ADMIN=smoke-admin

FAILED=0
result() { printf 'RESULT %s %s %s\n' "$1" "$2" "$3"; }
ok()   { result "$1" PASS "$2"; }
fail() { result "$1" FAIL "$2"; FAILED=1; }
expect() {   # expect STEP WANTED-EXIT COMMAND...: the command's exit code, its output kept in $OUT
    local step=$1 want=$2; shift 2
    OUT=$("$@" 2>&1); local rc=$?
    if [ "$rc" = "$want" ]; then ok "$step" "exit $rc"; else fail "$step" "exit $rc, wanted $want: $(printf '%s' "$OUT" | tail -n 3 | tr '\n' ' ')"; fi
}
says() { case $OUT in *"$2"*) ok "$1" "says: $2" ;; *) fail "$1" "does not say '$2': $(printf '%s' "$OUT" | tail -n 2 | tr '\n' ' ')" ;; esac; }
port() { sed -n 's/^LESTO_PORT=\([0-9][0-9]*\)[[:space:]]*$/\1/p' "$CONFIG" | tail -n 1; }
health() {
    python3 -c 'import sys, urllib.request
try: print(urllib.request.urlopen(f"http://127.0.0.1:{sys.argv[1]}/api/v1/health", timeout=5).status)
except Exception as e: print(getattr(e, "code", e))' "$(port)"
}
wait_healthy() { local n=0; while [ $n -lt 60 ]; do [ "$(health)" = 200 ] && return 0; sleep 1; n=$((n + 1)); done; return 1; }
untouched() {   # nothing of a server install exists (after a refusal)
    if [ -e "$UNIT_FILE" ] || [ -e /etc/lesto ] || [ -e "$DATA_DIR" ] || getent passwd lesto >/dev/null; then
        fail "$1" "something was created"; else ok "$1" "no unit, no /etc/lesto, no data dir, no account"; fi
}

[ "$(id -u)" = 0 ] || { echo "run as root: sudo bash $0 WHEEL [PREVIOUS-WHEEL]" >&2; exit 2; }
[ -f "$WHEEL" ] || { echo "usage: sudo bash $0 WHEEL [PREVIOUS-WHEEL]" >&2; exit 2; }
[ -d /run/systemd/system ] || { echo "no systemd here" >&2; exit 2; }
if [ -n "$ZIPDIR" ] && { [ ! -f "$ZIPDIR/install.sh" ] || [ ! -f "$ZIPDIR/uninstall.sh" ]; }; then
    echo "ZIPDIR ($ZIPDIR) is not an unpacked release zip: no install.sh and uninstall.sh in it" >&2; exit 2
fi
for found in "$VENV" /opt/lesto /etc/lesto "$DATA_DIR" "$LOG_DIR" "$UNIT_FILE" "$LINK"; do
    [ -e "$found" ] || [ -L "$found" ] || continue
    echo "refusing: $found exists; this is not a fresh throwaway machine" >&2; exit 2
done
if getent passwd lesto >/dev/null || getent passwd "$OTHER" >/dev/null; then
    echo "refusing: the account lesto or $OTHER exists; this is not a fresh throwaway machine" >&2; exit 2
fi

# ---- 0. what the guide's first line installs
if command -v apt-get >/dev/null; then
    expect packages 0 sh -c 'apt-get update -q && DEBIAN_FRONTEND=noninteractive apt-get install -y -q python3 python3-venv'
fi

# ---- 1. refused: a venv of an ordinary user (what pipx and pip --user amount to), started with sudo
useradd --create-home "$OTHER" || { fail other-user "useradd failed"; exit 1; }
HOME_VENV=/home/$OTHER/v
expect user-venv 0 runuser -u "$OTHER" -- sh -c "python3 -m venv $HOME_VENV && $HOME_VENV/bin/pip install -q '$WHEEL'"
expect user-venv-service-install 2 "$HOME_VENV/bin/lesto" service install
says user-venv-service-install "not root"
expect user-venv-setup 2 "$HOME_VENV/bin/lesto" setup --unattended
untouched user-venv-untouched
if command -v pipx >/dev/null; then
    expect pipx-install 0 runuser -u "$OTHER" -- pipx install "$WHEEL"
    expect pipx-service-install 2 "/home/$OTHER/.local/bin/lesto" service install
    untouched pipx-untouched
else
    result pipx SKIP "pipx is not installed (apt-get install pipx to run this leg)"
fi

# ---- 2. the guide, verbatim (a local wheel in place of `lesto`)
FIRST=${PREVIOUS:-$WHEEL}
expect venv 0 python3 -m venv "$VENV"
expect pip-install 0 "$VENV/bin/pip" install -q "$FIRST"
expect link 0 ln -s "$VENV/bin/lesto" "$LINK"

# ---- 3. refused: a parent directory a group can write (before anything exists), then put back
chmod g+w /opt
expect group-writable-parent 2 lesto service install
says group-writable-parent "is writable by group"
untouched group-writable-parent-untouched
chmod g-w /opt

expect setup 0 lesto setup --unattended
expect service-install 0 lesto service install
if wait_healthy; then ok health "200 on port $(port)"; else fail health "no 200 within 60 s: $(tail -n 5 "$LOG_DIR/server.log" 2>/dev/null | tr '\n' ' ')"; fi
PASSWORD=$(python3 -c 'import secrets; print(secrets.token_urlsafe(18))')
OUT=$(printf '%s\n' "$PASSWORD" | lesto setup --first-admin --admin "$ADMIN" --password-stdin 2>&1); rc=$?
if [ $rc = 0 ]; then ok first-admin "created"; else fail first-admin "exit $rc: $(printf '%s' "$OUT" | tail -n 2 | tr '\n' ' ')"; fi
case $OUT in *"$PASSWORD"*) fail first-admin-secret "the password was printed" ;; *) ok first-admin-secret "not printed" ;; esac

# ---- 4. what the machine looks like now
uid=$(id -u lesto 2>/dev/null || echo none)
if [ "$uid" != none ] && [ "$uid" -lt 1000 ]; then ok account-uid "$uid"; else fail account-uid "$uid"; fi
entry=$(getent passwd lesto)
case $entry in *":$DATA_DIR:"*nologin) ok account-entry "$entry" ;; *) fail account-entry "$entry" ;; esac
modes="$(stat -c '%a %U:%G' /etc/lesto) | $(stat -c '%a %U:%G' "$DATA_DIR") | $(stat -c '%a %U:%G' "$LOG_DIR") | $(stat -c '%a %U' "$CONFIG")"
if [ "$modes" = "755 root:root | 750 lesto:lesto | 750 lesto:lesto | 644 root" ]; then ok modes "$modes"; else fail modes "$modes"; fi
strays=$(find "$DATA_DIR" "$LOG_DIR" ! -user lesto | head -n 5)
if [ -z "$strays" ]; then ok data-owner "everything in the data and log dirs is lesto's"; else fail data-owner "$strays"; fi
expect status 0 lesto service status
says status ": running"
says status "unit: matches this version"
grep -q "^ExecStart=$VENV/bin/python3 -I -m lesto serve\$" "$UNIT_FILE" && ok unit-execstart "venv python with -I" || fail unit-execstart "$(grep ExecStart "$UNIT_FILE")"
proc_user=$(ps -o user= -p "$(systemctl show -p MainPID --value lesto.service)" 2>/dev/null | tr -d ' ')
if [ "$proc_user" = lesto ]; then ok process-user lesto; else fail process-user "$proc_user"; fi

# ---- 5. the data commands, as root and as the service account: both reach the service's database, neither leaves
#         a root-owned file
expect user-list-as-root 0 lesto user list --local
says user-list-as-root "$ADMIN"
expect user-list-as-service 0 runuser -u lesto -- "$LINK" user list --local
says user-list-as-service "$ADMIN"
OUT=$(printf '%s\n' "$PASSWORD" | lesto user add second-user --local --password-stdin 2>&1) && ok user-add-as-root "created" || fail user-add-as-root "$OUT"
strays=$(find "$DATA_DIR" "$LOG_DIR" ! -user lesto | head -n 5)
if [ -z "$strays" ]; then ok data-owner-after "still all lesto's"; else fail data-owner-after "$strays"; fi
expect client-as-ordinary-user 0 runuser -u "$OTHER" -- "$LINK" --version

# ---- 6. systemd restarts it after kill -9
kill -9 "$(systemctl show -p MainPID --value lesto.service)"
sleep 8
if wait_healthy; then ok restart-after-kill "healthy again"; else fail restart-after-kill "not healthy within 60 s"; fi

# ---- 7. upgrade (only with a previous wheel): pip install -U, restart, the users are still there
if [ -n "$PREVIOUS" ]; then
    expect upgrade-pip 0 "$VENV/bin/pip" install -q -U "$WHEEL"
    expect upgrade-restart 0 lesto service restart
    if wait_healthy; then ok upgrade-health "200"; else fail upgrade-health "no 200 within 60 s"; fi
    expect upgrade-users 0 lesto user list --local
    says upgrade-users "$ADMIN"
    expect upgrade-status 0 lesto service status
    case $OUT in *"unit: matches this version"*|*"unit: differs from this version's (run: sudo lesto service install)"*) ok upgrade-unit-line "present" ;;
                 *) fail upgrade-unit-line "no unit line" ;; esac
else
    result upgrade SKIP "no previous wheel given"
fi

# ---- 8. refused later too: pip run as another user leaves files root does not own
touch "$VENV/lib/stray.py" && chown "$OTHER" "$VENV/lib/stray.py"
expect foreign-file 2 lesto service restart
says foreign-file "not owned by root"
rm -f "$VENV/lib/stray.py"

# ---- 9. the zip's install.sh and uninstall.sh over the RUNNING venv service: refused, nothing changed (TKT-333)
machine_state() {   # what a refusal must leave as it was: the unit (inode, mtime, content), the process, the link, /opt
    printf 'unit=%s sum=%s pid=%s link=%s opt=%s db=%s' "$(stat -c '%i %Y %s' "$UNIT_FILE" 2>&1)" \
        "$(sha256sum < "$UNIT_FILE" 2>&1 | cut -c1-16)" "$(systemctl show -p MainPID --value lesto.service)" \
        "$(readlink "$LINK" 2>&1)" "$(ls -d /opt/lesto* 2>/dev/null | tr '\n' ',')" "$(stat -c '%i' "$DATA_DIR/lesto.db" 2>&1)"
}
same_state() { local now; now=$(machine_state); if [ "$now" = "$2" ]; then ok "$1" "$now"; else fail "$1" "before: $2 | after: $now"; fi; }
if [ -n "$ZIPDIR" ]; then
    wait_healthy || fail zip-over-venv-precondition "the venv service is not healthy before the step"
    BEFORE=$(machine_state)
    for mode in "--unattended --yes" "--dry-run" "--reconfigure --yes"; do
        step=zip-install-over-venv$(printf '%s' "$mode" | tr -d ' ' | tr -s - -)
        # shellcheck disable=SC2086  # $mode is a list of flags
        expect "$step" 2 bash "$ZIPDIR/install.sh" $mode
        says "$step" "installed from a pip virtual environment ($VENV)"
        # the whole sequence in the first message (TKT-333, F1), one command per line under a `#` line that says
        # what it is for, so each line can be pasted as it is (TKT-338; these lines ran on Debian 12 and Ubuntu 24.04)
        says "$step" "  # 1. remove that service"
        says "$step" "
  sudo $VENV/bin/lesto service uninstall
"
        says "$step" "
  sudo rm $LINK
"
        says "$step" "  # 3. this installer again"
        says "$step" "/install.sh $mode
"
        says "$step" "Nothing was changed."
        same_state "$step-unchanged" "$BEFORE"
    done
    if [ "$(health)" = 200 ]; then ok zip-install-over-venv-health "still 200"; else fail zip-install-over-venv-health "$(health)"; fi
    expect zip-install-over-venv-status 0 lesto service status
    says zip-install-over-venv-status ": running"
    [ -e /run/lesto-install.lock ] && fail zip-install-over-venv-lock "the install lock was left" || ok zip-install-over-venv-lock "no lock"
    for mode in "" "--dry-run" "--purge --yes"; do
        step=zip-uninstall-over-venv$(printf '%s' "$mode" | tr -d ' ' | tr -s - -)
        # shellcheck disable=SC2086
        expect "$step" 2 bash "$ZIPDIR/uninstall.sh" $mode
        says "$step" "installed from a pip virtual environment ($VENV)"
        says "$step" "Nothing was changed."
        same_state "$step-unchanged" "$BEFORE"
    done
    if [ -f "$CONFIG" ] && getent passwd lesto >/dev/null && [ "$(health)" = 200 ]; then
        ok zip-uninstall-over-venv-kept "settings, account and the running service are still there"
    else
        fail zip-uninstall-over-venv-kept "config: $(ls "$CONFIG" 2>&1); health: $(health)"
    fi
else
    result zip-over-venv SKIP "no ZIPDIR given (an unpacked release zip as the last argument runs this leg)"
fi

# ---- 10. uninstall keeps the data
expect uninstall 0 lesto service uninstall
if [ ! -e "$UNIT_FILE" ] && [ -f "$DATA_DIR/lesto.db" ] && [ -f "$CONFIG" ] && getent passwd lesto >/dev/null; then
    ok uninstall-keeps-data "unit gone; database, settings and account kept"
else
    fail uninstall-keeps-data "unit: $(ls "$UNIT_FILE" 2>&1); db: $(ls "$DATA_DIR/lesto.db" 2>&1)"
fi

# ---- 11. the unit is gone, the venv's command is still linked: install.sh refuses on the link alone (TKT-333)
if [ -n "$ZIPDIR" ]; then
    expect zip-install-over-venv-link 2 bash "$ZIPDIR/install.sh" --unattended --yes
    says zip-install-over-venv-link "$LINK is a link to $VENV/bin/lesto"
    says zip-install-over-venv-link "Nothing was changed."
    if [ "$(readlink "$LINK")" = "$VENV/bin/lesto" ] && [ ! -e /opt/lesto ] && [ ! -e "$UNIT_FILE" ] && [ -f "$DATA_DIR/lesto.db" ]; then
        ok zip-install-over-venv-link-unchanged "link, no /opt/lesto, no unit, database kept"
    else
        fail zip-install-over-venv-link-unchanged "link: $(readlink "$LINK" 2>&1); /opt: $(ls /opt | tr '\n' ' ')"
    fi
    # uninstall.sh --purge must not delete the data the venv route was promised to keep; plain uninstall.sh has
    # nothing to do and leaves the link
    kept() {
        if [ "$(readlink "$LINK")" = "$VENV/bin/lesto" ] && [ -f "$DATA_DIR/lesto.db" ] && [ -f "$CONFIG" ] && getent passwd lesto >/dev/null; then
            ok "$1" "link, database, settings and account kept"
        else
            fail "$1" "link: $(readlink "$LINK" 2>&1); db: $(ls "$DATA_DIR/lesto.db" 2>&1); config: $(ls "$CONFIG" 2>&1)"
        fi
    }
    for mode in "--purge --yes" "--purge --dry-run"; do
        step=zip-purge-over-venv-link$(printf '%s' "$mode" | tr -d ' ' | tr -s - -)
        # shellcheck disable=SC2086
        expect "$step" 2 bash "$ZIPDIR/uninstall.sh" $mode
        says "$step" "uninstall.sh --purge: refusing: $LINK is a link to $VENV/bin/lesto"
        says "$step" "
  sudo rm $LINK
"
        says "$step" "  # 3. this uninstaller again"
        says "$step" "/uninstall.sh $mode
"
        says "$step" "Nothing was changed."
        kept "$step-kept"
    done
    expect zip-uninstall-over-venv-link 0 bash "$ZIPDIR/uninstall.sh"
    says zip-uninstall-over-venv-link "nothing to do"
    kept zip-uninstall-over-venv-link-kept

    # ---- 12. a service file that is a LINK is never taken for the zip's, even when its target holds the zip's exact
    #          first line (TKT-333): install.sh refuses, uninstall.sh leaves it
    FAKE_UNIT=/root/lesto-smoke-linked.service
    printf '# lesto packaged install: /opt/lesto (written by lesto service 0.0.0)\n[Unit]\nDescription=smoke\n' > "$FAKE_UNIT"
    ln -s "$FAKE_UNIT" "$UNIT_FILE"
    for mode in "--unattended --yes" "--dry-run"; do
        step=zip-install-linked-unit$(printf '%s' "$mode" | tr -d ' ' | tr -s - -)
        # shellcheck disable=SC2086
        expect "$step" 2 bash "$ZIPDIR/install.sh" $mode
        says "$step" "was not written by lesto service"
        says "$step" "Nothing was changed."
    done
    expect zip-uninstall-linked-unit 0 bash "$ZIPDIR/uninstall.sh"
    if [ "$(readlink "$UNIT_FILE")" = "$FAKE_UNIT" ] && [ -f "$FAKE_UNIT" ] && [ ! -e /opt/lesto ]; then
        ok zip-linked-unit-unchanged "the link and its target are as they were; no /opt/lesto"
    else
        fail zip-linked-unit-unchanged "unit: $(ls -l "$UNIT_FILE" 2>&1); /opt: $(ls /opt | tr '\n' ' ')"
    fi
    kept zip-linked-unit-data-kept
    rm -f "$UNIT_FILE" "$FAKE_UNIT"      # this step's own two files

    # ---- 13. the move to the zip, as the refusal of step 9 lists it: step 1 (service uninstall) was step 10 above;
    #          now its step 2 and step 3. One install.sh run, no second refusal, the venv install's data and users.
    expect switch-remove-link 0 rm "$LINK"
    expect switch-install 0 bash "$ZIPDIR/install.sh" --unattended --yes
    if wait_healthy; then ok switch-health "200 on port $(port)"; else fail switch-health "no 200 within 60 s"; fi
    if [ "$(readlink "$LINK")" = /opt/lesto/bin/lesto ]; then ok switch-link "$(readlink "$LINK")"; else fail switch-link "$(readlink "$LINK" 2>&1)"; fi
    case $(head -n 1 "$UNIT_FILE" 2>&1) in
        "# lesto packaged install: /opt/lesto "*) ok switch-unit "the zip's marker line" ;;
        *) fail switch-unit "$(head -n 1 "$UNIT_FILE" 2>&1)" ;;
    esac
    expect switch-users 0 lesto user list --local
    says switch-users "$ADMIN"
fi

[ "$FAILED" = 0 ] && echo "ALL PASS" || echo "SOME FAILED"
exit "$FAILED"
