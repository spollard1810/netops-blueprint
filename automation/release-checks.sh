#!/bin/sh
# Run on a trusted release builder, never on the AWX VM or a privileged PR worker.
# Requires the project's Python environment, kubectl, Docker and outbound schema access.
set -eu
cd "$(dirname "$0")/.."
sh lab/queue.sh --metrics
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
schema=https://raw.githubusercontent.com/yannh/kubernetes-json-schema/8f3a9bddccbbf525cf0ec3580f752659011e1fa8
for app in operator awx argocd; do
    kubectl kustomize "deploy/k8s/$app" > "$work/$app.yaml"
done
cp deploy/k8s/apps.yaml "$work/"
cp deploy/k8s/recorder-app.yaml "$work/"
kubectl kustomize inventory > "$work/recorder-config.yaml"
# Validate custom resources against the exact rendered CRDs; upstream core schemas omit CRD itself.
python automation/validate-crds.py "$work"
docker run --rm -v "$work:/manifests:ro" \
    ghcr.io/yannh/kubeconform:v0.7.0@sha256:85dbef6b4b312b99133decc9c6fc9495e9fc5f92293d4ff3b7e1b30f5611823c \
    -strict -summary -kubernetes-version 1.34.0 -skip CustomResourceDefinition,AWX,AppProject,Application \
    -schema-location "$schema/"'{{.NormalizedKubernetesVersion}}-standalone{{.StrictSuffix}}/{{.ResourceKind}}{{.KindSuffix}}.json' /manifests
for diagram in examples/topology.mmd topology/*.mmd; do
    [ -f "$diagram" ] || continue
    docker run --rm -i --network none --memory=768m --cpus=1 \
        ghcr.io/mermaid-js/mermaid-cli/mermaid-cli:11.12.0@sha256:bad64c9d9ad917c8dfbe9d9e9c162b96f6615ff019b37058638d16eb27ce7783 \
        -i - -o /tmp/topology.svg < "$diagram"
done
