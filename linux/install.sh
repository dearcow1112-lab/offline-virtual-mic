#!/usr/bin/env bash
set -euo pipefail
umask 077
source_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)
data_home=${XDG_DATA_HOME:-$HOME/.local/share}
config_home=${XDG_CONFIG_HOME:-$HOME/.config}
destination="$data_home/local-web-mic"

if (( EUID == 0 )); then
    echo "Run ./install.sh as your desktop user. It will use sudo for missing system packages."
    exit 1
fi
if [[ "$data_home" != /* || "$config_home" != /* ||
      "$data_home$config_home" == *$'\n'* ]]; then
    echo "Use absolute XDG data and config directories without newlines." >&2
    exit 1
fi
if [[ -L "$destination" ||
      ( -e "$destination" && ! -f "$destination/.managed-install" ) ]]; then
    echo "The target already exists and is not managed by this installer: $destination" >&2
    exit 1
fi
if [[ "$source_dir" == "$destination" ]]; then
    echo "Run install.sh from the extracted ZIP or source checkout." >&2
    exit 1
fi

packages=(pulseaudio-utils openssl python3 python3-venv python3-gi
          gir1.2-gtk-3.0 gir1.2-ayatanaappindicator3-0.1 iproute2 util-linux)
missing=()
for package in "${packages[@]}"; do
    if [[ $(dpkg-query -W -f='${Status}' "$package" 2>/dev/null || true) != "install ok installed" ]]; then
        missing+=("$package")
    fi
done
if (( ${#missing[@]} )); then
    if ! command -v apt-get >/dev/null || ! command -v sudo >/dev/null; then
        printf 'Install these system packages before retrying: %s\n' "${missing[*]}" >&2
        exit 1
    fi
    sudo apt-get update
    sudo apt-get install -y "${missing[@]}"
fi

python=/usr/bin/python3
"$python" -c 'import sys; sys.exit(sys.version_info < (3, 10))' || {
    echo "Python 3.10 or later is required." >&2
    exit 1
}
mkdir -p -- "$destination"
destination=$(cd -- "$destination" && pwd -P)
"$python" -I "$source_dir/stop_installation.py" "$destination"
touch -- "$destination/.managed-install"

"$python" -m venv --system-site-packages "$destination/.venv"
venv="$destination/.venv/bin/python"
pip=("$venv" -m pip --isolated --disable-pip-version-check)
if ! "${pip[@]}" install --ignore-installed --no-index --find-links "$source_dir/wheels" \
        -r "$source_dir/requirements.txt"; then
    echo "Local wheels did not match this system. Trying PyPI."
    "${pip[@]}" install --ignore-installed --index-url https://pypi.org/simple \
        -r "$source_dir/requirements.txt"
fi
for file in server.py tray.py index.html worklet.js test_security.py test_worklet.js requirements.txt stop_installation.py; do
    install -m 644 -- "$source_dir/$file" "$destination/$file"
done
install -m 755 -- "$source_dir/mic_ctl.sh" "$destination/mic_ctl.sh"
install -m 755 -- "$source_dir/uninstall.sh" "$destination/uninstall.sh"
"$venv" "$destination/server.py" --prepare

"$python" - "$destination" "$data_home" "$config_home" <<'PY'
from pathlib import Path
import sys


def argument(path):
    value = str(path).replace("%", "%%")
    value = "".join("\\" + char if char in '\\"$`' else char for char in value)
    return '"' + value.replace("\\", "\\\\") + '"'


root, data, config = map(Path, sys.argv[1:])
desktop = (
    "[Desktop Entry]\nType=Application\nName=Local Web Mic\n"
    "Comment=Use your Android phone as a microphone\n"
    f"Exec={argument(root / '.venv/bin/python')} {argument(root / 'tray.py')}\n"
    "Icon=audio-input-microphone\nTerminal=false\n"
)
for folder, extra in ((data / "applications", "Categories=AudioVideo;Audio;\n"),
                      (config / "autostart", "OnlyShowIn=XFCE;\n")):
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / "local-web-mic-distribution.desktop"
    target.write_text(desktop + extra, encoding="utf-8")
PY
printf 'Installed Local Web Mic to %s. Open it from the applications menu.\n' "$destination"
