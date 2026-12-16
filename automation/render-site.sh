#!/bin/sh
# Trusted builder only. No mounts, credentials or network in the renderer.
set -eu
inventory=${1:?inventory file}
root=${2:?site directory}
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
netops --inventory "$inventory" site-source "$root" > "$work/observed.mmd"
if ! cmp -s "$root/observed.mmd" "$work/observed.mmd" || ! test -s "$root/observed.png" || ! test -s "$root/observed.sha256"; then
    docker run --rm --network none --memory=768m --cpus=1 -i \
        ghcr.io/mermaid-js/mermaid-cli/mermaid-cli:11.12.0@sha256:bad64c9d9ad917c8dfbe9d9e9c162b96f6615ff019b37058638d16eb27ce7783 \
        -i - -o - -e png -w 1800 -q < "$work/observed.mmd" > "$work/observed.png"
    mv "$work/observed.png" "$root/observed.png"
    mv "$work/observed.mmd" "$root/observed.mmd"
fi
python - "$root" <<'PY'
import hashlib
from pathlib import Path
import sys
root = Path(sys.argv[1])
image = (root / 'observed.png').read_bytes()
if not image.startswith(b'\x89PNG\r\n\x1a\n'):
    raise SystemExit('invalid renderer output')
source = (root / 'observed.mmd').read_text(encoding='utf-8').encode()
(root / 'observed.sha256').write_text(hashlib.sha256(source + b'\0' + image).hexdigest() + '\n')
PY
