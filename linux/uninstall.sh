#!/usr/bin/env bash
set -euo pipefail
data_home=${XDG_DATA_HOME:-$HOME/.local/share}
config_home=${XDG_CONFIG_HOME:-$HOME/.config}
destination="$data_home/local-web-mic"

if (( EUID == 0 )); then
    echo "Run this uninstaller as the desktop user who installed it." >&2
    exit 1
fi
if [[ "$data_home" != /* || "$config_home" != /* || -L "$destination" ||
      ! -f "$destination/.managed-install" ]]; then
    echo "No ZIP installation was found at $destination." >&2
    exit 1
fi
destination=$(cd -- "$destination" && pwd -P)
if [[ -L "$destination/stop_installation.py" || -L "$destination/mic_ctl.sh" ]]; then
    echo "The installed cleanup files are not regular copies." >&2
    exit 1
fi
helper="$destination/stop_installation.py"
if [[ -f "$helper" ]]; then
    /usr/bin/python3 -I "$helper" "$destination"
fi
if [[ -x "$destination/mic_ctl.sh" ]]; then
    "$destination/mic_ctl.sh" stop-owned
fi
for launcher in "$data_home/applications/local-web-mic-distribution.desktop" \
                "$config_home/autostart/local-web-mic-distribution.desktop"; do
    if [[ -f "$launcher" ]]; then
        unlink -- "$launcher"
    fi
done
rm -r -- "$destination"
echo "Removed the ZIP installation of Local Web Mic."
