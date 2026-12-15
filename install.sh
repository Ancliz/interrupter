#!/usr/bin/env bash
# Install or update the interrupter on the machine linux-voice-assistant runs on, and (re)start it. Safe to
# run again.
#
#   ./install.sh --lva DIR  install or update it, and give linux-voice-assistant its add-on, so no words are
#                           lost. DIR is the folder with linux-voice-assistant's docker-compose.yml
#   ./install.sh            install or update only the interrupter
#   ./install.sh --remove   stop it and take its services away
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
UNITS="$HOME/.config/systemd/user"
CONFIG="$HOME/.config/interrupter"
SERVICES=(interrupter-mic.service interrupter.service)
LVA=""

case "${1:-}" in
    --remove)
        systemctl --user disable --now "${SERVICES[@]}" || true
        rm -f "${SERVICES[@]/#/$UNITS/}"
        systemctl --user daemon-reload
        echo "Removed. Its settings are still in $CONFIG."
        exit 0 ;;
    --lva)
        LVA="${2:?--lva needs the folder with the docker-compose.yml of linux-voice-assistant}"
        [ -f "$LVA/docker-compose.yml" ] || { echo "there's no docker-compose.yml in $LVA" >&2; exit 1; } ;;
    "") ;;
    *) sed -n '2,/^set -euo/{/^set -euo/d;p}' "$0" | sed 's/^# \{0,1\}//'; exit 2 ;;
esac

for needed in pipewire pw-record python3; do
    command -v "$needed" >/dev/null || { echo "$needed isn't installed" >&2; exit 1; }
done

[ -x "$HERE/.venv/bin/python" ] || python3 -m venv "$HERE/.venv"
"$HERE/.venv/bin/pip" install -q -r "$HERE/requirements.txt"

mkdir -p "$CONFIG" "$UNITS"
[ -f "$CONFIG/env" ] || install -m 600 "$HERE/env.example" "$CONFIG/env"

for service in "${SERVICES[@]}"; do
    sed "s|@HERE@|$HERE|g" "$HERE/$service" > "$UNITS/$service"
done
systemctl --user daemon-reload
systemctl --user enable "${SERVICES[@]}"
systemctl --user restart interrupter-mic.service
sleep 2
systemctl --user restart interrupter.service
sleep 3
systemctl --user --no-pager --lines 0 status "${SERVICES[@]}" | grep -E "Active|●" || true
echo "Its log: journalctl --user -u interrupter -f"

if [ -n "$LVA" ]; then
    OVERRIDE="$LVA/docker-compose.override.yml"
    NEW="$(sed "s|@HERE@|$HERE|g" "$HERE/compose.override.yaml")"
    if [ -f "$OVERRIDE" ] && [ "$(cat "$OVERRIDE")" != "$NEW" ]; then
        echo "$OVERRIDE is already there, so it's left alone. Merge this into it, then recreate linux-voice-assistant:" >&2
        echo "$NEW" >&2
        exit 1
    fi
    printf '%s' "$NEW" > "$OVERRIDE"
    (cd "$LVA" && docker compose up -d)
    echo "linux-voice-assistant has the add-on."
fi