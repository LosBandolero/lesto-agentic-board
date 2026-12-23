# Sourced by bin/install-service, bin/restart and bin/restore: which checkout an installed service belongs to.
# The callers set DIR to this checkout's physical path. No side effects.

# Service names (TKT-240, ADR-0013 §4). A new install gets the lesto names; one that already exists under the
# pre-rename name keeps it, so nobody has to reinstall. com.lesto.server and lesto.service are the packaged
# install's (lesto/service.py) and are never a checkout's.
UNIT_NEW=lesto-checkout.service
UNIT_OLD=baton.service
LABEL_NEW=com.lesto.checkout
LABEL_OLD=com.baton.server

# The checkout an installed service runs, from its plist or unit file: the WorkingDirectory, else the folder
# above ProgramArguments[0] / ExecStart (<checkout>/bin/start). "" if neither can be read.
service_checkout() {
  local f="$1" d="" prog=""
  case "$f" in
    *.plist)
      d="$(sed -n 's:.*<key>WorkingDirectory</key>[[:space:]]*<string>\([^<]*\)</string>.*:\1:p' "$f" | head -1)"
      if [ -z "$d" ] && command -v plutil >/dev/null 2>&1; then
        d="$(plutil -extract WorkingDirectory raw -o - "$f" 2>/dev/null)" || d=""   # newer plutil prints its error on stdout
      fi
      if [ -z "$d" ]; then
        prog="$(sed -n 's:.*<key>ProgramArguments</key>[[:space:]]*<array>[[:space:]]*<string>\([^<]*\)</string>.*:\1:p' "$f" | head -1)"
        if [ -z "$prog" ] && command -v plutil >/dev/null 2>&1; then
          prog="$(plutil -extract ProgramArguments.0 raw -o - "$f" 2>/dev/null)" || prog=""
        fi
      fi ;;
    *)
      d="$(sed -n 's/^WorkingDirectory=//p' "$f" | head -1)"
      if [ -z "$d" ]; then
        prog="$(sed -n 's/^ExecStart=//p' "$f" | head -1)"
        prog="${prog#\"}"; prog="${prog%%\"*}"
      fi
      d="${d//%%/%}"; prog="${prog//%%/%}" ;;
  esac
  case "$prog" in */bin/start) d="${prog%/bin/start}" ;; esac
  printf '%s' "$d"
}

# True when both paths are the same existing directory (same device and inode), however they are spelled: on a
# case-insensitive disk (macOS) "pwd -P" keeps the letter case that was typed, so text can differ (TKT-269).
same_dir() {
  [ -n "$1" ] && [ -n "$2" ] && [ -d "$1" ] && [ -d "$2" ] && [ "$1" -ef "$2" ]
}

# True only when the service in that plist or unit file runs this checkout. Unreadable or another checkout: false.
service_is_ours() {
  local theirs
  [ -f "$1" ] || return 1
  theirs="$(service_checkout "$1")"
  same_dir "$theirs" "$DIR"
}

# True when the command line in $1 runs <this checkout>/server.py by an absolute path, however that path is
# spelled. The path may hold spaces, so every "/..." tail of the text before "/server.py" is tried as a folder.
cmd_runs_our_server() {
  local rest="$1 "
  case "$rest" in *"/server.py "*) ;; *) return 1 ;; esac
  rest="${rest%%/server.py *}"
  while :; do
    case "$rest" in /*) same_dir "$rest" "$DIR" && return 0 ;; esac
    case "$rest" in *" "*) rest="${rest#* }" ;; *) return 1 ;; esac
  done
}
