#!/usr/bin/env bash
# Renders every manifest variant into <out-dir>: the base, single-node, personal, and the base with every
# component.
#
#   scripts/ci/render-manifests.sh <out-dir>
set -euo pipefail

mkdir -p "$1"
out="$(cd "$1" && pwd -P)"
here="$(dirname "$0")"
kit="$here/../../deploy/kubernetes"

kubectl kustomize "$kit/base" > "$out/base.yaml"
kubectl kustomize "$kit/single-node" > "$out/single-node.yaml"
kubectl kustomize "$kit/personal" > "$out/personal.yaml"

every="$(mktemp -d)"
trap 'rm -rf -- "$every"' EXIT
components=()
for component in "$kit"/components/*/; do
  components+=("$(basename "$component")")
done
# The receiver's public origin is the one value a component refuses to render without; an example stands in for it.
"$here/write-kustomization.sh" "$every" --config FACTORY_WEBHOOK_PUBLIC_URL=https://hooks.factory.example \
  base "${components[@]}"
kubectl kustomize "$every" > "$out/every-component.yaml"
