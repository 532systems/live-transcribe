#!/usr/bin/env bash
# Table-top demo: bring this machine into the proper state and check it. The same script on both
# machines; which one this is stands in config/demo.local (ROLE=transcribe or ROLE=story).
#
#   scripts/demo.sh setup transcribe|story   once: local settings, token, service units (no sudo)
#   sudo scripts/demo_root_setup.sh          once: firewall, start at power-on, Wi-Fi profile
#   scripts/demo.sh up                       start the services and wait until they are ready
#   scripts/demo.sh check [--deep] [--json]  the checks, one line each; exit code 1 if one fails
#   scripts/demo.sh arm                      use the demo network now and at every boot
#   scripts/demo.sh home                     back to the usual network
#   scripts/demo.sh wifi                     name and password of the demo network, and the address to open
#   scripts/demo.sh status                   services and network in short
#   scripts/demo.sh down [--remove]          stop the services (--remove: also take the units out)
#   scripts/demo.sh shutdown                 power this machine off cleanly (asks for your password over ssh)
#
# docs/DEMO.md is the run sheet.
set -uo pipefail
cd "$(dirname "$0")/.."
ROOT=$(pwd)
ENV=config/demo.local
UNITS_DIR="$HOME/.config/systemd/user"
export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"        # so systemctl --user works over ssh

get() { [ -f "$ENV" ] && grep -E "^$1=" "$ENV" | tail -1 | cut -d= -f2- | tr -d '\r'; }
die() { echo "demo: $*" >&2; exit 1; }
need_env() { [ -f "$ENV" ] || die "$ENV is missing: run scripts/demo.sh setup transcribe|story first"; }
role() { local r; r=$(get ROLE); [ -n "$r" ] || die "no ROLE in $ENV"; echo "$r"; }
# the story machine runs a second language model only where config/story.local.toml names one ([synthesis] writer_url)
writer_wanted() { [ "$(role)" = story ] && grep -Eqs '^[[:space:]]*writer_url[[:space:]]*=[[:space:]]*"[^"]' config/story.local.toml; }
units() {
  if [ "$(role)" = transcribe ]; then echo "livetx"
  else echo "llm image-worker voice-worker livestory$(writer_wanted && echo ' writer-llm')"; fi
}
preflight() {
  if [ "$(role)" = transcribe ]; then .venv/bin/python -m livetx.preflight "$@"
  else env PYTHONPATH=src .venv-story/bin/python -m livestory.preflight "$@"; fi
}
token() { python3 -c 'import secrets; print(secrets.token_hex(16))'; }
password() {                                 # easy to type on a laptop: four groups, no look-alike characters
  python3 -c 'import secrets; a="abcdefghjkmnpqrstuvwxyz23456789"; print("-".join("".join(secrets.choice(a) for _ in range(4)) for _ in range(4)))'
}

# ---------------------------------------------------------------------------------- setup
cmd_setup() {
  local want="${1:-$(get ROLE)}"
  case "$want" in transcribe|story) ;; *) die "usage: scripts/demo.sh setup transcribe|story" ;; esac
  if [ ! -f "$ENV" ]; then
    [ "$want" = transcribe ] || die "$ENV is missing: copy it from the transcription machine first (scripts/demo.sh setup transcribe there), it holds the shared password and token"
    local dev; dev=$(nmcli -t -f DEVICE,TYPE dev | grep ':wifi$' | head -1 | cut -d: -f1)
    [ -n "$dev" ] || die "no Wi-Fi device found"
    umask 077
    cat > "$ENV" <<EOF
# Table-top demo settings of this machine. Not in git. The same file on both machines except ROLE.
ROLE=transcribe
SSID=spark-demo
PSK=$(password)
WIFI_DEV=$dev
BAND=a
CHANNEL=36
AP_ADDR=192.168.77.1
PEER_ADDR=192.168.77.2
AP_PROFILE=spark-demo-ap
CLIENT_PROFILE=spark-demo
TOKEN=$(token)
EOF
    echo "wrote $ENV (network name, password, token)"
  fi
  chmod 600 "$ENV"
  sed -i "s/^ROLE=.*/ROLE=$want/" "$ENV"
  local tok ap; tok=$(get TOKEN); ap=$(get AP_ADDR)
  [ -n "$tok" ] && [ -n "$ap" ] || die "$ENV is incomplete"

  if [ "$want" = transcribe ]; then
    local f=config/local.toml
    if [ ! -f "$f" ]; then
      ( umask 077; printf '# This machine'"'"'s settings (not in git). Written by scripts/demo.sh setup.\n[server]\nhost = "0.0.0.0"          # reachable on the demo network; the firewall admits only that network\n\n[stage]\ntoken = "%s"\n' "$tok" > "$f" )
      echo "wrote $f (listens on all interfaces, with the stage token)"
    elif grep -q "\"$tok\"" "$f" && grep -Eq '^host *= *"0\.0\.0\.0"' "$f"; then
      echo "$f already has host and token"
    else
      die "$f exists but does not have host = \"0.0.0.0\" under [server] and token = \"<TOKEN of $ENV>\" under [stage]; add them by hand"
    fi
  else
    local f=config/story.local.toml
    [ -f "$f" ] || die "$f is missing (the story service's local settings)"
    python3 - "$f" "http://$ap:8080" "$tok" <<'EOF' || die "could not update config/story.local.toml"
import re, sys
path, url, token = sys.argv[1:]
text = open(path, encoding="utf-8").read()
m = re.search(r"(?ms)^\[spark1\]\n(.*?)(?=^\[|\Z)", text)
body = f'url = "{url}"      # the transcription machine on the demo network\ntoken = "{token}"\n\n'
text = text[:m.start(1)] + body + text[m.end(1):] if m else f"[spark1]\n{body}" + text
open(path, "w", encoding="utf-8").write(text)
EOF
    chmod 600 "$f"
    echo "updated $f ([spark1] url = http://$ap:8080, token)"
  fi

  mkdir -p "$UNITS_DIR"
  for u in $(units) demo-bootlog; do
    install -m 644 "deploy/$u.service" "$UNITS_DIR/$u.service" || die "deploy/$u.service is missing"
  done
  systemctl --user daemon-reload || die "systemctl --user does not work in this shell"
  systemctl --user enable $(units) demo-bootlog >/dev/null 2>&1 || die "could not enable the units"
  echo "installed and enabled: $(units) demo-bootlog (not started; that is 'scripts/demo.sh up')"
  if [ "$(loginctl show-user "$USER" -p Linger --value 2>/dev/null)" != yes ]; then
    echo
    echo "Next, once on this machine:   sudo scripts/demo_root_setup.sh"
  fi
}

# ---------------------------------------------------------------------------------- services
by_hand() {                                  # what was started by hand and would be in the units' way
  if [ "$(role)" = story ]; then
    scripts/story.sh stop >/dev/null 2>&1 || true
  else
    local port pid main; port=8080
    pid=$(ss -ltnpH "sport = :$port" 2>/dev/null | sed -n 's/.*pid=\([0-9]*\).*/\1/p' | head -1)
    main=$(systemctl --user show livetx -p MainPID --value 2>/dev/null)
    if [ -n "$pid" ] && [ "$pid" != "$main" ]; then
      echo "stopping the service that was started by hand on port $port (pid $pid)"
      kill "$pid" 2>/dev/null; for _ in $(seq 1 40); do kill -0 "$pid" 2>/dev/null || break; sleep 0.25; done
    fi
  fi
}

cmd_up() {
  need_env
  [ -f "$UNITS_DIR/$(units | cut -d' ' -f1).service" ] || die "the units are not installed: run scripts/demo.sh setup $(role)"
  by_hand
  if writer_wanted && [ ! -f "$UNITS_DIR/writer-llm.service" ]; then        # named in the settings after 'setup' was run
    install -m 644 deploy/writer-llm.service "$UNITS_DIR/writer-llm.service" || die "deploy/writer-llm.service is missing"
  elif ! writer_wanted && [ -f "$UNITS_DIR/writer-llm.service" ]; then      # no longer named: it would only take memory
    systemctl --user disable --now writer-llm >/dev/null 2>&1
    rm -f "$UNITS_DIR/writer-llm.service"
    echo "the second language model is no longer named in config/story.local.toml: stopped and removed its unit"
  fi
  systemctl --user daemon-reload
  systemctl --user enable --now $(units) || die "could not start the units"
  echo "started: $(units). Waiting until this machine is ready (models load; up to 10 minutes) ..."
  local t0=$SECONDS last="" now
  while [ $((SECONDS - t0)) -lt 600 ]; do
    # ready = nothing fails that this machine can put right by waiting; the other machine, the
    # network and the microphones are reported by the check afterwards, not waited for
    now=$(preflight --json 2>/dev/null | python3 -c '
import json, sys
OUTSIDE = {"peer", "laptop", "story_heartbeat", "audio_device", "audio_levels", "wifi", "network", "spark1", "token"}
try:
    r = json.load(sys.stdin)
except Exception:
    print("no answer yet"); sys.exit(0)
own = r.get("transcribe") if "checks" not in r else r
if not own:
    print("no answer yet"); sys.exit(0)
bad = [c["title"] for c in own["checks"] if c["status"] == "fail" and c["key"] not in OUTSIDE]
slow = [c["title"] for c in own["checks"] if c["status"] == "warn" and c["key"] in ("model_final", "llm", "writer", "image", "voice_worker", "workers")]
print("ready" if not bad and not slow else "waiting for: " + ", ".join((bad + slow)[:6]))' 2>/dev/null)
    [ "$now" != "$last" ] && { printf '  %3d s  %s\n' $((SECONDS - t0)) "$now"; last="$now"; }
    [ "$now" = ready ] && break
    sleep 5
  done
  echo
  cmd_check
}

cmd_down() {
  need_env
  systemctl --user stop $(units) 2>/dev/null
  echo "stopped: $(units)"
  if [ "${1:-}" = --remove ]; then
    systemctl --user disable $(units) demo-bootlog >/dev/null 2>&1
    for u in $(units) demo-bootlog; do rm -f "$UNITS_DIR/$u.service"; done
    systemctl --user daemon-reload
    echo "units removed"
  fi
}

cmd_check() { need_env; preflight "$@"; }

cmd_status() {
  need_env
  for u in $(units); do printf '%-14s %s\n' "$u" "$(systemctl --user is-active "$u" 2>/dev/null)"; done
  printf '%-14s %s\n' "at power-on" "$([ "$(loginctl show-user "$USER" -p Linger --value 2>/dev/null)" = yes ] && echo "services start without a login" || echo "NOT set up (sudo scripts/demo_root_setup.sh)")"
  local dev; dev=$(get WIFI_DEV)
  printf '%-14s %s\n' "wifi" "$(nmcli -t -f GENERAL.CONNECTION,IP4.ADDRESS dev show "$dev" 2>/dev/null | cut -d: -f2- | paste -sd' ')"
}

# ---------------------------------------------------------------------------------- network
SAVED=config/demo.autoconnect.saved         # the other Wi-Fi profiles that joined by themselves before arming

others_off() {                              # while armed, no other known Wi-Fi may be joined by itself: a machine that
  local keep="$1" name                      # found the office or home network first would stay there for good
  nmcli -t -f NAME,TYPE,AUTOCONNECT con show | grep ':802-11-wireless:yes$' | sed 's/:802-11-wireless:yes$//' | while IFS= read -r name; do
    [ "$name" = "$keep" ] && continue
    grep -qxF "$name" "$SAVED" 2>/dev/null || printf '%s\n' "$name" >> "$SAVED"
    nmcli con mod "$name" connection.autoconnect no && echo "  while armed, \"$name\" is not joined by itself"
  done
}
others_on() {
  local name
  [ -f "$SAVED" ] || return 0
  while IFS= read -r name; do
    [ -n "$name" ] && nmcli con mod "$name" connection.autoconnect yes 2>/dev/null
  done < "$SAVED"
  rm -f "$SAVED"
}

cmd_arm() {
  need_env
  local dev; dev=$(get WIFI_DEV)
  if [ "$(role)" = transcribe ]; then
    local p; p=$(get AP_PROFILE)
    nmcli -t -f NAME con show | grep -qx "$p" || die "the Wi-Fi profile $p does not exist: sudo scripts/demo_root_setup.sh"
    nmcli con mod "$p" connection.autoconnect yes connection.autoconnect-priority 100 || die "not allowed to change the profile (sudo scripts/demo_root_setup.sh sets that up)"
    nmcli con up "$p" >/dev/null || die "the access point did not come up; see: journalctl -u NetworkManager -n 50"
    others_off "$p"
    echo "ARMED: this machine now is the Wi-Fi network \"$(get SSID)\" ($(get AP_ADDR)) and will be at every boot."
    echo "It has no internet over Wi-Fi any more. Back to normal: scripts/demo.sh home"
  else
    local p; p=$(get CLIENT_PROFILE)
    nmcli -t -f NAME con show | grep -qx "$p" || die "the Wi-Fi profile $p does not exist: sudo scripts/demo_root_setup.sh"
    nmcli con mod "$p" connection.autoconnect yes connection.autoconnect-priority 100 connection.autoconnect-retries 0
    others_off "$p"
    if nmcli con up "$p" >/dev/null 2>&1; then
      echo "ARMED: joined \"$(get SSID)\" as $(get PEER_ADDR); from now on this machine waits for that network and joins no other."
    else
      echo "ARMED, but \"$(get SSID)\" is not in range right now: this machine joins it as soon as it appears, and no other."
    fi
    echo "Back to normal: scripts/demo.sh home"
  fi
}

cmd_home() {
  need_env
  local dev p; dev=$(get WIFI_DEV)
  if [ "$(role)" = transcribe ]; then
    p=$(get AP_PROFILE)
    nmcli con mod "$p" connection.autoconnect no 2>/dev/null
  else
    p=$(get CLIENT_PROFILE)
  fi
  others_on
  nmcli con down "$p" >/dev/null 2>&1
  nmcli dev connect "$dev" >/dev/null 2>&1 || echo "note: no known Wi-Fi network in range right now"
  echo "HOME: Wi-Fi is $(nmcli -t -f GENERAL.CONNECTION dev show "$dev" | cut -d: -f2-)"
  [ "$(role)" = transcribe ] && echo "The demo network will not come up at boot until 'scripts/demo.sh arm'."
}

cmd_wifi() {
  need_env
  echo "Wi-Fi network:  $(get SSID)"
  echo "Password:       $(get PSK)"
  echo "Open:           http://$(get AP_ADDR):8080/preflight   (then / for the audience, /operator for you)"
}

cmd_shutdown() {                             # a talk that is still running is closed properly at the next start
  echo "powering off $(hostname) ..."
  systemctl poweroff 2>/dev/null || sudo poweroff
}

# ---------------------------------------------------------------------------------- boot timeline
cmd_bootlog() {                              # run by demo-bootlog.service at every boot: what became ready when
  need_env
  mkdir -p data/logs
  local log=data/logs/demo_boot.log t0=$SECONDS last="" now
  echo "$(date '+%F %T') boot of $(hostname) ($(role)); up for $(cut -d. -f1 /proc/uptime) s" >> "$log"
  while [ $((SECONDS - t0)) -lt 1200 ]; do
    now=$(preflight --json 2>/dev/null | python3 -c '
import json, sys
try:
    r = json.load(sys.stdin)
except Exception:
    print("service does not answer"); sys.exit(0)
reports = [x for x in (r.values() if "checks" not in r else [r]) if x]
bad = sorted(c["key"] for x in reports for c in x["checks"] if c["status"] == "fail")
print("READY" if not bad else "not ready: " + " ".join(bad))' 2>/dev/null)
    if [ "$now" != "$last" ]; then echo "$(date '+%F %T') +$(cut -d. -f1 /proc/uptime) s  ${now:-no answer}" >> "$log"; last="$now"; fi
    [ "$now" = READY ] && break
    sleep 5
  done
  [ "$last" = READY ] || echo "$(date '+%F %T') gave up watching after 20 minutes" >> "$log"
  { echo "--- the full check at $(date '+%T'):"; preflight 2>&1; echo; } >> "$log"
}

case "${1:-}" in
  setup)   shift; cmd_setup "$@" ;;
  up)      cmd_up ;;
  down)    shift; cmd_down "$@" ;;
  check)   shift; cmd_check "$@" ;;
  arm)     cmd_arm ;;
  home)    cmd_home ;;
  wifi)    cmd_wifi ;;
  status)  cmd_status ;;
  bootlog) cmd_bootlog ;;
  shutdown) cmd_shutdown ;;
  *) sed -n '2,16p' "$0" | sed 's/^# \{0,1\}//'; exit 2 ;;
esac
