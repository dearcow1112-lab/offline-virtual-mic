#!/usr/bin/env bash
set -euo pipefail
cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.."
repo=$PWD
bundle_dir=
if (( $# )); then
    if [[ $# != 2 || $1 != --bundle-dir || $2 != /* || -e $2 ]]; then
        echo "Usage: $0 [--bundle-dir /absolute/new/path]" >&2
        exit 2
    fi
    bundle_dir=$2
fi
scratch=$(mktemp -d)
trap 'rm -r -- "$scratch"' EXIT
mkdir -p "$scratch/context" "$scratch/source/linux" "$scratch/source/packaging/offline" "$scratch/release"
for file in server.py tray.py stop_installation.py index.html worklet.js mic_ctl.sh; do
    cp -- "linux/$file" "$scratch/source/linux/$file"
done
cp packaging/offline/{entry.py,offline.spec} "$scratch/source/packaging/offline/"
if [[ ${LOCAL_WEB_MIC_REUSE_BUILDER:-0} != 1 ]]; then
    cp packaging/offline/Dockerfile "$scratch/context/"
    mkdir "$scratch/context/linux"
    cp linux/requirements.txt "$scratch/context/linux/"
    python3 -m venv "$scratch/download-venv"
    "$scratch/download-venv/bin/python" -m pip --disable-pip-version-check download \
        --only-binary=:all: --implementation cp --python-version 3.11 --abi cp311 \
        --platform manylinux2014_x86_64 --platform manylinux_2_17_x86_64 \
        --platform manylinux_2_28_x86_64 --timeout 60 \
        -r linux/requirements.txt pyinstaller==6.22.0 typing-extensions \
        -d "$scratch/context/wheels"
    docker build --platform linux/amd64 -t local-web-mic-offline-builder "$scratch/context"
fi
docker run --rm --network none --platform linux/amd64 --user "$(id -u):$(id -g)" \
    -e PYINSTALLER_CONFIG_DIR=/tmp/pyinstaller-cache \
    -v "$scratch/source:/source:ro" -v "$scratch/release:/release" \
    local-web-mic-offline-builder /build-venv/bin/pyinstaller \
    --workpath /tmp/work --distpath /release /source/packaging/offline/offline.spec
chmod 755 "$scratch/release/bundle/_internal/mic_ctl.sh"
if [[ -n "$bundle_dir" ]]; then
    mv -- "$scratch/release/bundle" "$bundle_dir"
    exit 0
fi
install -m 755 packaging/offline/install.sh packaging/offline/uninstall.sh "$scratch/release/"
install -m 644 README.md "$scratch/release/"
(
    cd "$scratch/release"
    zip -q -X -y -r "$scratch/release.zip" install.sh uninstall.sh README.md bundle
)
mkdir -p dist
mv -- "$scratch/release.zip" "$repo/dist/local-web-mic-linux-offline-x86_64.zip"
