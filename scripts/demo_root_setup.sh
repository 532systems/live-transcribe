#!/usr/bin/env bash
# One-time system setup for the table-top demo (two machines and a laptop, no switch). Run once on
# each machine, after `scripts/demo.sh setup` has written config/demo.local:
#
#   sudo scripts/demo_root_setup.sh            do it
#   sudo scripts/demo_root_setup.sh --show     only print what it would do
#   sudo scripts/demo_root_setup.sh --undo     take everything back
#
# What it changes, and nothing else:
#   1. lingering for the user who called sudo: their services start at power-on, without a login
#   2. firewall (ufw): admits the demo network 192.168.77.0/24 on the Wi-Fi device to the web pages
#      (transcription machine only) and to ssh; on the transcription machine also address hand-out (DHCP)
#   3. NetworkManager: the Wi-Fi profile of the demo network, stored system-wide so that it comes up
#      at boot. Transcription machine: the access point (not started, not armed). Story machine: the
#      client profile with a fixed address.
#   4. one polkit rule: this user may switch NetworkManager connections without a desktop session
#      (needed for `scripts/demo.sh arm|home` over ssh and at boot)
set -euo pipefail

MODE=apply
case "${1:-}" in --show) MODE=show ;; --undo) MODE=undo ;; "") ;; *) echo "usage: sudo $0 [--show|--undo]" >&2; exit 2 ;; esac
[ "$(id -u)" = 0 ] || { echo "run it with sudo: sudo $0" >&2; exit 1; }
WHO="${SUDO_USER:-}"
[ -n "$WHO" ] && [ "$WHO" != root ] || { echo "run it with sudo from your own account, not as root" >&2; exit 1; }

cd "$(dirname "$0")/.."
ENV=config/demo.local
[ -f "$ENV" ] || { echo "$ENV is missing: run scripts/demo.sh setup first (as yourself, without sudo)" >&2; exit 1; }
get() { grep -E "^$1=" "$ENV" | tail -1 | cut -d= -f2- | tr -d '\r'; }     # the file is read, never executed
ROLE=$(get ROLE); SSID=$(get SSID); PSK=$(get PSK); DEV=$(get WIFI_DEV)
AP_ADDR=$(get AP_ADDR); PEER_ADDR=$(get PEER_ADDR); AP_PROFILE=$(get AP_PROFILE); CLIENT_PROFILE=$(get CLIENT_PROFILE)
BAND=$(get BAND); CHANNEL=$(get CHANNEL)
NET="${AP_ADDR%.*}.0/24"
for v in ROLE SSID PSK DEV AP_ADDR PEER_ADDR AP_PROFILE CLIENT_PROFILE BAND CHANNEL; do
  [ -n "${!v}" ] || { echo "$ENV: $v is not set" >&2; exit 1; }
done
case "$ROLE" in transcribe|story) ;; *) echo "$ENV: ROLE must be transcribe or story" >&2; exit 1 ;; esac
[[ "$SSID$DEV$AP_PROFILE$CLIENT_PROFILE" =~ ^[A-Za-z0-9._-]+$ ]] || { echo "$ENV: unexpected characters in a name" >&2; exit 1; }
[ ${#PSK} -ge 8 ] || { echo "$ENV: the Wi-Fi password needs at least 8 characters" >&2; exit 1; }
ip link show "$DEV" >/dev/null 2>&1 || { echo "there is no network device $DEV on this machine" >&2; exit 1; }

RULES=/etc/polkit-1/rules.d/49-spark-demo.rules
say() { echo; echo "== $*"; }
run() {                                     # print the command (password hidden), run it unless --show
  local shown="$*"; shown="${shown//$PSK/********}"
  echo "   $shown"
  [ "$MODE" = show ] || "$@"
}
fw() {                                      # fw "comment" rule...   (a rule is deleted without its comment)
  local note="$1"; shift
  if [ "$MODE" = undo ]; then run ufw delete "$@" || true; else run ufw "$@" comment "$note"; fi
}

echo "machine: $(hostname), role: $ROLE, user: $WHO, Wi-Fi device: $DEV, demo network: $SSID ($NET)"
[ "$MODE" = show ] && echo "(--show: nothing is changed)"

say "1. services of $WHO start at power-on"
if [ "$MODE" = undo ]; then run loginctl disable-linger "$WHO"; else run loginctl enable-linger "$WHO"; fi

say "2. firewall"
if [ "$ROLE" = transcribe ]; then
  fw 'spark-demo: address hand-out' allow in on "$DEV" proto udp from any port 68 to any port 67
  fw 'spark-demo: name lookups (answered with no)' allow in on "$DEV" proto udp from "$NET" to any port 53
  fw 'spark-demo: web pages' allow in on "$DEV" proto tcp from "$NET" to any port 8080
fi
fw 'spark-demo: ssh' allow in on "$DEV" proto tcp from "$NET" to any port 22
[ "$MODE" = show ] || { echo; ufw status | sed 's/^/   /'; }

say "3. Wi-Fi profile of the demo network"
PROFILE=$([ "$ROLE" = transcribe ] && echo "$AP_PROFILE" || echo "$CLIENT_PROFILE")
if nmcli -t -f NAME con show | grep -qx "$PROFILE"; then run nmcli con delete "$PROFILE"; fi
if [ "$MODE" != undo ]; then
  if [ "$ROLE" = transcribe ]; then
    # the access point: address hand-out by NetworkManager ("shared"), never started by itself until armed
    run nmcli con add type wifi ifname "$DEV" con-name "$AP_PROFILE" ssid "$SSID" \
      802-11-wireless.mode ap 802-11-wireless.band "$BAND" 802-11-wireless.channel "$CHANNEL" \
      802-11-wireless.powersave 2 \
      wifi-sec.key-mgmt wpa-psk wifi-sec.proto rsn wifi-sec.pairwise ccmp wifi-sec.group ccmp wifi-sec.psk "$PSK" \
      ipv4.method shared ipv4.addresses "$AP_ADDR/24" ipv6.method disabled \
      connection.autoconnect no connection.autoconnect-priority 100
  else
    # the client: fixed address, no route to anywhere else, joins whenever the network is there, tries for ever
    run nmcli con add type wifi ifname "$DEV" con-name "$CLIENT_PROFILE" ssid "$SSID" \
      802-11-wireless.powersave 2 \
      wifi-sec.key-mgmt wpa-psk wifi-sec.psk "$PSK" \
      ipv4.method manual ipv4.addresses "$PEER_ADDR/24" ipv4.never-default yes ipv6.method disabled \
      connection.autoconnect yes connection.autoconnect-priority 100 connection.autoconnect-retries 0
  fi
fi

say "4. $WHO may switch network connections without a desktop session"
if [ "$MODE" = undo ]; then
  run rm -f "$RULES"
else
  echo "   write $RULES"
  if [ "$MODE" = apply ]; then
    cat > "$RULES" <<EOF
// Table-top demo (scripts/demo_root_setup.sh): lets $WHO bring NetworkManager connections up and down
// and change their autoconnect setting from ssh and from services, as a desktop session already may.
polkit.addRule(function(action, subject) {
    if (subject.user == "$WHO" &&
        (action.id == "org.freedesktop.NetworkManager.network-control" ||
         action.id == "org.freedesktop.NetworkManager.settings.modify.system" ||
         action.id == "org.freedesktop.NetworkManager.wifi.share.protected" ||
         action.id == "org.freedesktop.NetworkManager.wifi.scan")) {
        return polkit.Result.YES;
    }
});
EOF
    chmod 644 "$RULES"
  fi
fi

echo
case "$MODE" in
  show) echo "Nothing was changed. Run without --show to apply." ;;
  undo) echo "Taken back. The services' unit files are removed with: scripts/demo.sh down --remove" ;;
  *)    echo "Done. Next, as yourself: scripts/demo.sh up     (then scripts/demo.sh check)" ;;
esac
