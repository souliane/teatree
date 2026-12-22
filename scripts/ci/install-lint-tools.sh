#!/usr/bin/env bash
# Installs the pinned actionlint, shellcheck, kubectl and kubeconform the workflow and manifest lints use, each download
# checked against its sha256, and puts them first on the job's PATH, so the lints are the same on every runner and need
# no Docker daemon.
#
#   scripts/ci/install-lint-tools.sh
set -euo pipefail

actionlint_version=1.7.12
shellcheck_version=v0.11.0
kubectl_version=v1.37.4
kubeconform_version=v0.8.0
case "$(uname -m)" in
  x86_64)
    actionlint_build=linux_amd64 actionlint_sha256=8aca8db96f1b94770f1b0d72b6dddcb1ebb8123cb3712530b08cc387b349a3d8
    shellcheck_build=linux.x86_64 shellcheck_sha256=b7af85e41cc99489dcc21d66c6d5f3685138f06d34651e6d34b42ec6d54fe6f6
    kube_build=amd64 kubectl_sha256=dbb78632a3ce9f64c5dbe98bf4200d3063ef67f806745cdf95caf0e1497f4ca8
    kubeconform_sha256=9bc2bffbf71f261128533edaf912153948b7ff238f9a531ae6d34466ec287883
    ;;
  aarch64 | arm64)
    actionlint_build=linux_arm64 actionlint_sha256=325e971b6ba9bfa504672e29be93c24981eeb1c07576d730e9f7c8805afff0c6
    shellcheck_build=linux.aarch64 shellcheck_sha256=68a8133197a50beb8803f8d42f9908d1af1c5540d4bb05fdfca8c1fa47decefc
    kube_build=arm64 kubectl_sha256=266da77a984d697e61062c7e37ddfee81b95804913ea7e564a9188a04784d871
    kubeconform_sha256=1f53fc8e81258197a35e8603054162a5af1de8c5af13746c71ab680d9534ed87
    ;;
  *)
    echo "::error::no pinned lint tools for $(uname -m)" >&2
    exit 1
    ;;
esac

bin="${RUNNER_TEMP:?set by the runner}/lint-tools"
mkdir -p "$bin"
download="$(mktemp)"
trap 'rm -f "$download"' EXIT

install_from() {
  local url=$1 sha256=$2 tool=$3 member=${4:-} strip=${5:-0}
  curl -fsSL --retry 3 -o "$download" "$url"
  echo "$sha256  $download" | sha256sum --check --strict --quiet -
  if [ -n "$member" ]; then
    tar -xzf "$download" -C "$bin" --strip-components="$strip" "$member"
  else
    install -m 0755 "$download" "$bin/$tool"
  fi
}

install_from \
  "https://github.com/rhysd/actionlint/releases/download/v${actionlint_version}/actionlint_${actionlint_version}_${actionlint_build}.tar.gz" \
  "$actionlint_sha256" actionlint actionlint
install_from \
  "https://github.com/koalaman/shellcheck/releases/download/${shellcheck_version}/shellcheck-${shellcheck_version}.${shellcheck_build}.tar.gz" \
  "$shellcheck_sha256" shellcheck "shellcheck-${shellcheck_version}/shellcheck" 1
install_from "https://dl.k8s.io/release/${kubectl_version}/bin/linux/${kube_build}/kubectl" "$kubectl_sha256" kubectl
install_from \
  "https://github.com/yannh/kubeconform/releases/download/${kubeconform_version}/kubeconform-linux-${kube_build}.tar.gz" \
  "$kubeconform_sha256" kubeconform kubeconform
"$bin/actionlint" -version
"$bin/shellcheck" --version
"$bin/kubectl" version --client
"$bin/kubeconform" -v
echo "$bin" >>"${GITHUB_PATH:?set by the runner}"
