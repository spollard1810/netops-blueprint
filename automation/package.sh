#!/bin/bash
# Run from a reviewed, clean export, on a separate x86_64 release builder, never the appliance.
set -euo pipefail
umask 077
: "${CACHE:?absolute directory with pinned runtime inputs}"
: "${SIGNING_KEY:?absolute path to external Ed25519 release key}"
: "${OUT:?absolute release output directory outside the export}"
[[ $CACHE = /* && $SIGNING_KEY = /* && $OUT = /* && ! -e state && ! -e .env && ! -e .git ]]
version=$(cat VERSION)
[[ $version =~ ^[0-9]+\.[0-9]+\.[0-9]+(-rc[0-9]+)?$ ]]
mkdir -p "$OUT"
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
root=$work/netops
mkdir -p "$root"/{manifests,sbom}
for entry in VERSION install.sh netopsctl deploy automation tools apps packages examples tests snippets inventory intent catalog docs lab .gitignore .gitattributes .python-version README.md AGENT_PROMPT.md AGENTS.md pyproject.toml uv.lock renovate.json; do
  cp -a "$entry" "$root/"
done
if find "$root" \( -type l -o -name '*.key' -o -name '*.pem' -o -name '*.env' -o -name '.env*' -o -name '*.password' -o -name '*.log' -o -name __pycache__ -o -name generated -o -name offline.yaml -o -name identity-offline.yaml \) -print | grep .; then echo 'Unexpected local artifacts; use a clean source export'; exit 1; fi
chmod +x "$root"/{install.sh,netopsctl}
for item in argo operator awx; do cp "$CACHE/$item.yaml" "$root/manifests/"; done
cp "$CACHE/ee.tar.zst" "$root/manifests/"
grep -hE 'image: [^ ]+@sha256:' deploy/compose/services/*.yaml deploy/appliance/identity.yaml | awk '{print $2}' | grep -v keycloak | sort -u > "$root/manifests/compose.list"
(cd "$CACHE"; sha256sum -c "$root/deploy/appliance/k3s.sha256")
cp "$CACHE"/sbom/*.cdx.json "$root/sbom/"
[[ $(find "$root/sbom" -name '*.cdx.json' | wc -l) -ge 19 ]]
export SYFT_CHECK_FOR_APP_UPDATE=false
syft scan -q dir:"$root" -o cyclonedx-json="$work/application.cdx.json"
mv "$work/application.cdx.json" "$root/sbom/"
openssl pkey -in "$SIGNING_KEY" -pubout -out "$OUT/release.pub"
cd "$OUT"
for mode in online offline; do
  if [[ $mode == offline ]]; then
    mkdir -p "$root/offline"
    cp -a "$CACHE"/{debs,compose.tar.zst,controllers.tar.zst,k3s,k3s-airgap-images-amd64.tar.zst} "$root/offline/"
    syft scan -q dir:"$root/offline/debs" -o cyclonedx-json="$root/sbom/ubuntu.cdx.json"
  fi
  name="netops-$version-$mode.tar.gz"
  tar --sort=name --mtime=@0 --owner=0 --group=0 --numeric-owner -cf - -C "$work" netops | gzip -n -1 > "$name"
  sha256sum "$name" > "$name.sha256"
  openssl pkeyutl -sign -inkey "$SIGNING_KEY" -rawin -in "$name.sha256" -out "$name.sig"
  openssl pkeyutl -verify -pubin -inkey release.pub -rawin -in "$name.sha256" -sigfile "$name.sig"
  sha256sum -c "$name.sha256"
done
