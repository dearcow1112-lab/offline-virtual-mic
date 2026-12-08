#!/usr/bin/env bash
set -euo pipefail
cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.."
scratch=$(mktemp -d)
trap 'rm -r -- "$scratch"' EXIT
shopt -s nullglob
wheels=(linux/wheels/*.whl)
if (( ! ${#wheels[@]} )); then
    echo "Download the wheels in linux/wheels before building the ZIP." >&2
    exit 1
fi
zip -X -q "$scratch/release.zip" README.md \
    linux/{server.py,index.html,worklet.js,mic_ctl.sh,tray.py,test_security.py,test_worklet.js,requirements.txt,install.sh,uninstall.sh,stop_installation.py} \
    "${wheels[@]}"
mkdir -p dist
mv -- "$scratch/release.zip" dist/local-web-mic-linux.zip
echo "Built dist/local-web-mic-linux.zip"
