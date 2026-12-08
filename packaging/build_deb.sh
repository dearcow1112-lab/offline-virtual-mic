#!/usr/bin/env bash
set -euo pipefail
umask 022
cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.."
version=1.0.0
output="dist/local-web-mic_${version}_amd64.deb"
scratch=$(mktemp -d)
trap 'rm -r -- "$scratch"' EXIT
root="$scratch/package"
install -d "$root"/{DEBIAN,usr/bin,usr/lib,usr/share/applications,usr/share/doc/local-web-mic,etc/xdg/autostart}
app="$root/usr/lib/local-web-mic"
./packaging/build_offline.sh --bundle-dir "$app"
# The system package keeps credentials in the same per-user state directory
# as the original Debian package. The portable ZIP has its own separate state.
install -m 644 /dev/null "$app/_internal/.deb-install"
install -m 644 README.md "$root/usr/share/doc/local-web-mic/README.md"
size=$(du -sk "$root/usr" | cut -f 1)
cat > "$root/DEBIAN/control" <<CONTROL
Package: local-web-mic
Version: $version
Section: sound
Priority: optional
Architecture: amd64
Maintainer: Local Web Mic packaging <local-web-mic@localhost>
Installed-Size: $size
Depends: pulseaudio-utils, openssl, libgtk-3-0t64 | libgtk-3-0, gir1.2-gtk-3.0, gir1.2-ayatanaappindicator3-0.1, iproute2, util-linux
Description: Use an Android phone as a local Linux microphone
 Receive microphone audio over local HTTPS and WSS and expose it as a
 PulseAudio or PipeWire-Pulse input. The tray starts in the off state.
 Includes a standalone runtime for x86-64 Linux.
CONTROL
cat > "$root/DEBIAN/postinst" <<'SCRIPT'
#!/bin/sh
set -eu
case "$1" in
    configure)
        # Per-user credentials are created by the tray under each user's account.
        test -x "${DPKG_ROOT:-}/usr/lib/local-web-mic/tray"
        test -x "${DPKG_ROOT:-}/usr/lib/local-web-mic/server"
        ;;
esac
SCRIPT
cat > "$root/DEBIAN/prerm" <<'SCRIPT'
#!/bin/sh
set -eu
case "$1" in
    remove|upgrade|deconfigure)
        helper="${DPKG_ROOT:-}/usr/lib/local-web-mic/stop-installation"
        if [ -x "$helper" ]; then
            "$helper"
        fi
        ;;
esac
SCRIPT
cat > "$root/usr/bin/local-web-mic" <<'SCRIPT'
#!/bin/sh
exec /usr/lib/local-web-mic/tray "$@"
SCRIPT
cat > "$root/usr/share/applications/local-web-mic-distribution.desktop" <<'DESKTOP'
[Desktop Entry]
Type=Application
Name=Local Web Mic
Comment=Use your Android phone as a microphone
Exec=/usr/bin/local-web-mic
Icon=audio-input-microphone
Terminal=false
Categories=AudioVideo;Audio;
DESKTOP
sed '/^Categories=/d' \
    "$root/usr/share/applications/local-web-mic-distribution.desktop" \
    > "$root/etc/xdg/autostart/local-web-mic-distribution.desktop"
chmod 755 "$root/DEBIAN/postinst" "$root/DEBIAN/prerm" "$root/usr/bin/local-web-mic"
bash -n "$root/DEBIAN/postinst"
bash -n "$root/DEBIAN/prerm"
bash -n "$root/usr/bin/local-web-mic"
mkdir -p dist
dpkg-deb --root-owner-group -Zxz --build "$root" "$scratch/build.deb"
mv -- "$scratch/build.deb" "$output"
printf 'Built %s\n' "$output"
