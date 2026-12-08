#!/usr/bin/env bash
set -euo pipefail
umask 077
release=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)
data=${XDG_DATA_HOME:-$HOME/.local/share}
config=${XDG_CONFIG_HOME:-$HOME/.config}
bin=${LOCAL_WEB_MIC_BIN_DIR:-$HOME/.local/bin}
app="$data/local-web-mic"

if (( EUID == 0 )) || [[ $(uname -m) != x86_64 ]]; then
    echo "Run this installer as your regular desktop user on Linux x86-64." >&2
    exit 1
fi
missing=()
for tool in pactl pacat openssl ip flock; do
    command -v "$tool" >/dev/null || missing+=("$tool")
done
if (( ${#missing[@]} )); then
    printf 'Your desktop is missing these system tools: %s. Install them from your distribution media, then run this installer again.\n' "${missing[*]}" >&2
    exit 1
fi
for path in "$data" "$config" "$bin"; do
    if [[ "$path" != /* || "$path" == *$'\n'* || "$path" == *$'\t'* ]]; then
        echo "Use absolute paths for your desktop directories." >&2
        exit 1
    fi
done
if [[ -L "$app" || ( -e "$app" && ! -f "$app/.offline-install" ) ]]; then
    printf 'Another installation already uses %s. Uninstall it before installing this ZIP.\n' "$app" >&2
    exit 1
fi
if ! "$release/bundle/server" --help >/dev/null ||
   ! "$release/bundle/tray" --check-desktop-libraries; then
    echo "This bundle needs glibc 2.36 or newer plus the desktop GTK3 and GI libraries." >&2
    exit 1
fi

menu="$data/applications/local-web-mic.desktop"
autostart="$config/autostart/local-web-mic.desktop"
command="$bin/local-web-mic"
mkdir -p -- "$app/displaced" "$data/applications" "$config/autostart" "$bin"
if [[ -x "$app/bundle/stop-installation" ]]; then
    "$app/bundle/stop-installation"
fi
# Save any prior shortcut so uninstall can put it back.
if [[ ! -f "$app/.offline-install" ]]; then
    printf '%s\n' "$menu" "$autostart" "$command" > "$app/.offline-install"
    for pair in menu autostart command; do
        path=${!pair}
        if [[ -f "$path" || -L "$path" ]]; then
            cp -a -- "$path" "$app/displaced/$pair"
        fi
    done
elif [[ $(cat "$app/.offline-install") != "$(printf '%s\n' "$menu" "$autostart" "$command")" ]]; then
    echo "Use the same desktop directories as the existing offline installation." >&2
    exit 1
fi

stage=$(mktemp -d "$app/.stage.XXXXXX")
trap 'rm -r -- "$stage"' EXIT
cp -a -- "$release/bundle" "$stage/bundle"
install -m 755 "$release/uninstall.sh" "$app/uninstall.sh"
if [[ -d "$app/bundle" ]]; then mv -- "$app/bundle" "$stage/previous"; fi
mv -- "$stage/bundle" "$app/bundle"
if ! "$app/bundle/server" --prepare; then
    mv -- "$app/bundle" "$stage/failed"
    if [[ -d "$stage/previous" ]]; then mv -- "$stage/previous" "$app/bundle"; fi
    exit 1
fi
# Exec field quoting follows the desktop entry specification.
executable="$app/bundle/tray"
executable=${executable//\\/\\\\\\\\}
executable=${executable//\"/\\\\\"}
executable=${executable//\$/\\\\\$}
executable=${executable//\`/\\\\\`}
executable=${executable//%/%%}
cat > "$stage/launcher" <<DESKTOP
[Desktop Entry]
Type=Application
Name=Local Web Mic
Comment=Use your phone as a microphone
Exec="$executable"
Icon=audio-input-microphone
Terminal=false
Categories=AudioVideo;Audio;
DESKTOP
for target in "$menu" "$autostart"; do
    scratch=$(mktemp "${target}.XXXXXX")
    install -m 644 "$stage/launcher" "$scratch"
    mv -Tf -- "$scratch" "$target"
done
ln -sfnT -- "$app/bundle/tray" "$command"
echo "Local Web Mic is installed. Open it from the Applications menu."
