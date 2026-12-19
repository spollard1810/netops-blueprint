#!/bin/sh
# Run on a trusted release builder, never on the platform host or a privileged PR worker.
# Renders every Mermaid diagram offline to prove it parses (needs Docker).
set -eu
cd "$(dirname "$0")/.."
for diagram in examples/topology.mmd topology/*.mmd; do
    [ -f "$diagram" ] || continue
    docker run --rm -i --network none --memory=768m --cpus=1 \
        ghcr.io/mermaid-js/mermaid-cli/mermaid-cli:11.12.0@sha256:bad64c9d9ad917c8dfbe9d9e9c162b96f6615ff019b37058638d16eb27ce7783 \
        -i - -o /tmp/topology.svg < "$diagram"
done
