#!/usr/bin/env bash
set -euo pipefail
app="${XDG_DATA_HOME:-$HOME/.local/share}/local-web-mic"
if (( EUID == 0 )) || [[ -L "$app" || ! -f "$app/.offline-install" ]]; then
    echo "Run this as the desktop user who installed the offline bundle."
    exit 1
fi
mapfile -t paths < "$app/.offline-install"
if (( ${#paths[@]} != 3 )); then
    echo "The installation record is incomplete." >&2
    exit 1
fi
if [[ -x "$app/bundle/stop-installation" ]]; then
    "$app/bundle/stop-installation"
    "$app/bundle/_internal/mic_ctl.sh" stop-owned
fi
names=(menu autostart command)
for i in "${!names[@]}"; do
    path=${paths[i]}
    backup="$app/displaced/${names[i]}"
    if [[ -f "$backup" || -L "$backup" ]]; then
        mv -Tf -- "$backup" "$path"
    elif [[ -f "$path" || -L "$path" ]]; then
        unlink -- "$path"
    fi
done
rm -r -- "$app"
echo "Local Web Mic offline installation removed."
