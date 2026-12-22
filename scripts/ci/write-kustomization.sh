#!/usr/bin/env bash
# Writes <dir>/kustomization.yaml over one variant of the deploy kit and the components named, with an optional
# namespace (with the replacement that names the cluster-wide admission objects after it), an image every container
# runs instead of the placeholder `teatree`, and factory-config values merged in
# (a component that reads one needs it in this kustomization), and the API server's address written into every policy
# that reaches it (the one patch of docs/deploy.md, Instance values). kustomize takes a variant only by a relative
# path, so the kit is named relative to <dir>.
#
#   scripts/ci/write-kustomization.sh <dir> [--namespace NS] [--image REF:TAG] [--config NAME=VALUE ...]
#       [--api-server ADDRESS/32] <variant> [component ...]
set -euo pipefail

mkdir -p "$1"
dir="$(cd "$1" && pwd -P)"
shift
namespace=""
image=""
api_server=""
config=()
while [ "$#" -gt 0 ]; do
  case "$1" in
  --namespace) namespace="$2" && shift 2 ;;
  --image) image="$2" && shift 2 ;;
  --config) config+=("$2") && shift 2 ;;
  --api-server) api_server="$2" && shift 2 ;;
  *) break ;;
  esac
done
variant="$1"
shift

kit="$(cd "$(dirname "$0")/../../deploy/kubernetes" && pwd -P)"
kit_from_dir="$(python3 -c 'import os, sys; print(os.path.relpath(sys.argv[1], sys.argv[2]))' "$kit" "$dir")"
{
  echo "apiVersion: kustomize.config.k8s.io/v1beta1"
  echo "kind: Kustomization"
  [ -z "$namespace" ] || echo "namespace: $namespace"
  echo "resources:"
  echo "  - $kit_from_dir/$variant"
  if [ "$#" -gt 0 ]; then
    echo "components:"
    for component in "$@"; do
      echo "  - $kit_from_dir/components/$component"
    done
  fi
  if [ -n "$image" ]; then
    echo "images:"
    echo "  - name: teatree"
    echo "    newName: ${image%:*}"
    echo "    newTag: ${image##*:}"
  fi
  if [ -n "$api_server" ]; then
    # Pinned to teatree.deploy_layout (API_SERVER_LABEL, API_SERVER_LABEL_VALUE, API_SERVER_ADDRESS_PATH).
    echo "patches:"
    echo "  - target:"
    echo "      kind: NetworkPolicy"
    echo "      labelSelector: factory-egress=api-server"
    echo "    patch: |-"
    echo "      - op: replace"
    echo "        path: /spec/egress/0/to/0/ipBlock/cidr"
    echo "        value: $api_server"
  fi
  if [ -n "$namespace" ]; then
    # The admission objects are cluster-wide: name them after the namespace and bind them to it, as single-node does.
    cat <<'REPLACEMENTS'
replacements:
  - source:
      kind: ServiceAccount
      name: worker
      fieldPath: metadata.namespace
    targets:
      - select:
          kind: ValidatingAdmissionPolicy
        fieldPaths: [metadata.name]
        options:
          delimiter: "."
          index: 1
      - select:
          kind: ValidatingAdmissionPolicyBinding
        fieldPaths: [metadata.name, spec.policyName]
        options:
          delimiter: "."
          index: 1
      - select:
          kind: ValidatingAdmissionPolicyBinding
        fieldPaths: ["spec.matchResources.namespaceSelector.matchLabels.[kubernetes.io/metadata.name]"]
REPLACEMENTS
  fi
  if [ "${#config[@]}" -gt 0 ]; then
    echo "generatorOptions:"
    echo "  disableNameSuffixHash: true"
    echo "configMapGenerator:"
    echo "  - name: factory-config"
    echo "    behavior: merge"
    echo "    literals:"
    for literal in "${config[@]}"; do
      echo "      - $literal"
    done
  fi
} > "$dir/kustomization.yaml"
