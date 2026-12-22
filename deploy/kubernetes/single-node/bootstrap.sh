#!/usr/bin/env bash
# Turns one Linux server into a running teatree on single-node k3s, from flags only: it never prompts and never prints
# a secret value, and a second run with the same inputs changes nothing. --dry-run prints the plan and changes nothing.
# Run `bootstrap.sh --help` for the inputs; docs/deploy.md describes what each step does and how to roll it back.
set -euo pipefail

K3S_VERSION_PINNED="v1.37.3+k3s1"
K3S_MIN_MINOR=30 # the admission policy of the run pods (ValidatingAdmissionPolicy v1)
MIN_MEMORY_MB=4096
# Pinned to the agent-run PodTemplate by tests/test_deploy_single_node_bootstrap.py.
RUN_POD_REQUEST_MB=1024
MIN_DISK_MB=40960
INOTIFY_INSTANCES_FLOOR=512
POD_CIDR_DEFAULT="10.42.0.0/16" # k3s's own default cluster-cidr
FIELD_MANAGER="teatree-bootstrap"
ROLLOUT_TIMEOUT="15m"
# Pinned to teatree.secret_store.secret_mounts by tests/test_deploy_single_node_bootstrap.py.
FACTORY_SECRETS_NAME="factory-secrets"
PERSONAL_SECRETS_PREFIX="factory-personal-"
SET_UP_SECRETS_NAME="factory-sign-in"
# Pinned to teatree.deploy_layout and teatree.config.control_database by the same test.
DATABASE_IMAGE="postgres:17-trixie"
DATABASE_SECRET_NAME="factory-postgres"
DATABASE_URL_ID="factory-control-db-url"
API_SERVER_PLACEHOLDER="192.0.2.1/32"
API_SERVER_PORT=6443
KIT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd -P)"
# shellcheck source=deploy/kubernetes/worker_rollout.sh
. "$KIT_DIR/worker_rollout.sh"

usage() {
    cat <<EOF
Usage: bootstrap.sh --image REF --secrets-dir DIR --instance-dir DIR [options]
       bootstrap.sh --uninstall --instance-dir DIR [--yes]

  --image REF            the image every container runs; the instance kustomization must name exactly this image
  --image-archive FILE   import this image archive into k3s first (a locally built image), instead of pulling REF
  --secrets-dir DIR      one file per instance secret, named by its id; becomes the Secret ${FACTORY_SECRETS_NAME}
  --instance-dir DIR     the instance's own kustomization (it builds on deploy/kubernetes/single-node)
  --k3s-version V        the k3s release to install when none is present (default ${K3S_VERSION_PINNED})
  --ufw                  add the two firewall rules for the pod network to ufw (default: print them only)
  --allow-swap           let the kubelet start on a host with swap on (default off)
  --node-label K=V       a label for the node, repeatable (default none)
  --dry-run              print the plan; change nothing
  --root DIR             with --dry-run: read the host's files under DIR instead of /
  --uninstall            remove the instance, and k3s if this script installed it (a plan unless --yes)
  --yes                  with --uninstall: do it
EOF
}

say() { printf 'bootstrap: %s\n' "$*"; }
warn() { printf 'bootstrap: WARN %s\n' "$*" >&2; }
die() {
    printf 'bootstrap: FATAL %s\n' "$1" >&2
    exit "${2:-1}"
}

IMAGE="" IMAGE_ARCHIVE="" SECRETS_DIR="" INSTANCE_DIR="" K3S_VERSION="$K3S_VERSION_PINNED"
UFW=0 ALLOW_SWAP=0 DRY=0 UNINSTALL=0 YES=0 ROOT=""
NODE_LABELS=()
while [ $# -gt 0 ]; do
    case "$1" in
    --image | --image-archive | --secrets-dir | --instance-dir | --k3s-version | --node-label | --root)
        [ $# -ge 2 ] || die "$1 needs a value" 64
        case "$1" in
        --image) IMAGE="$2" ;;
        --image-archive) IMAGE_ARCHIVE="$2" ;;
        --secrets-dir) SECRETS_DIR="$2" ;;
        --instance-dir) INSTANCE_DIR="$2" ;;
        --k3s-version) K3S_VERSION="$2" ;;
        --node-label) NODE_LABELS+=("$2") ;;
        --root) ROOT="${2%/}" ;;
        esac
        shift 2
        ;;
    --ufw) UFW=1 && shift ;;
    --allow-swap) ALLOW_SWAP=1 && shift ;;
    --dry-run) DRY=1 && shift ;;
    --uninstall) UNINSTALL=1 && shift ;;
    --yes) YES=1 && shift ;;
    -h | --help) usage && exit 0 ;;
    *) die "unknown argument $1 (see --help)" 64 ;;
    esac
done

# --- Inputs -------------------------------------------------------------------------------------------------------
missing=()
[ -n "$INSTANCE_DIR" ] || missing+=(--instance-dir)
if [ "$UNINSTALL" = 0 ]; then
    [ -n "$IMAGE" ] || missing+=(--image)
    [ -n "$SECRETS_DIR" ] || missing+=(--secrets-dir)
fi
[ ${#missing[@]} -eq 0 ] || die "missing input: ${missing[*]} (see --help)" 64
[ "$YES" = 0 ] || [ "$UNINSTALL" = 1 ] || die "--yes is only for --uninstall" 64
[ "$UNINSTALL" = 0 ] || [ "$YES" = 1 ] || DRY=1
[ -z "$ROOT" ] || [ "$DRY" = 1 ] || die "--root is only for a dry run" 64
[[ "$K3S_VERSION" =~ ^v[0-9]+\.[0-9]+\.[0-9]+\+k3s[0-9]+$ ]] || die "--k3s-version ${K3S_VERSION} is not a k3s release name" 64
[ -f "$INSTANCE_DIR/kustomization.yaml" ] || die "--instance-dir ${INSTANCE_DIR} holds no kustomization.yaml" 64
if [ "$UNINSTALL" = 0 ]; then
    [ -d "$SECRETS_DIR" ] || die "--secrets-dir ${SECRETS_DIR} is not a directory" 64
    [ -z "$IMAGE_ARCHIVE" ] || [ -f "$IMAGE_ARCHIVE" ] || die "--image-archive ${IMAGE_ARCHIVE} is not a file" 64
    for label in ${NODE_LABELS[@]+"${NODE_LABELS[@]}"}; do
        [[ "$label" =~ ^[A-Za-z0-9./_-]+=[A-Za-z0-9._-]*$ ]] || die "--node-label ${label} is not KEY=VALUE" 64
    done
fi
[ "$DRY" = 0 ] || say "dry run: nothing is changed; each 'would' line is what a real run does"

# Every action that changes the host or the cluster goes through act: a dry run prints it instead.
act() {
    local what="$1"
    shift
    if [ "$DRY" = 1 ]; then
        say "would ${what}"
    else
        say "$what"
        "$@"
    fi
}

TMP="$(mktemp -d)"
trap 'rm -rf -- "$TMP"' EXIT

K3S_BIN="$ROOT/usr/local/bin/k3s"
K3S_CONFIG="$ROOT/etc/rancher/k3s/config.yaml"
K3S_KUBECONFIG="$ROOT/etc/rancher/k3s/k3s.yaml"
MODULES_FILE="$ROOT/etc/modules-load.d/teatree-k3s.conf"
SYSCTL_FILE="$ROOT/etc/sysctl.d/90-teatree-k3s.conf"
STATE_DIR="$ROOT/var/lib/teatree-bootstrap"
INSTALLED_MARKER="$STATE_DIR/k3s-installed"
UFW_MARKER="$STATE_DIR/ufw-rules"
# The control database's password and URL, written once on this host (mode 0600) and kept for every later run.
DATABASE_STATE_DIR="$STATE_DIR/control-database"

k3s_present() { [ -x "$K3S_BIN" ] || systemctl is-active --quiet k3s 2>/dev/null; }
kube() { k3s kubectl --kubeconfig "$K3S_KUBECONFIG" "$@"; }
kube_apply() { kube apply --server-side --field-manager="$FIELD_MANAGER" --force-conflicts -f "$1" >/dev/null; }

# Writes CONTENT (ending in one newline) to PATH with MODE when it differs; returns 0 when it changed.
put_file() {
    local path="$1" mode="$2" content="${3%$'\n'}"
    printf '%s\n' "$content" >"$TMP/candidate"
    if [ -f "$path" ] && cmp -s "$TMP/candidate" "$path"; then
        say "${path#"$ROOT"}: unchanged"
        return 1
    fi
    act "write ${path#"$ROOT"}" install -D -m "$mode" "$TMP/candidate" "$path"
}

operator_home() {
    if [ -n "${SUDO_USER:-}" ] && [ "$SUDO_USER" != root ]; then
        getent passwd "$SUDO_USER" | cut -d: -f6
    else
        echo /root
    fi
}

# --- Uninstall ----------------------------------------------------------------------------------------------------
uninstall() {
    local ns policy home
    say "uninstall: removes the instance (its claims and their data with it), and k3s only if this script installed it"
    if k3s_present; then
        kube kustomize "$INSTANCE_DIR" >"$TMP/rendered.yaml"
        ns="$(rendered_namespace)"
        if kube get namespace "$ns" >/dev/null 2>&1; then
            say "the claims of ${ns} and where their data is (deleted with them; copy it first if you need it):"
            kube get persistentvolumeclaims -n "$ns" -o custom-columns=CLAIM:.metadata.name,VOLUME:.spec.volumeName --no-headers || true
            act "delete the namespace ${ns}" kube delete namespace "$ns" --wait=true
        else
            say "namespace ${ns}: absent"
        fi
        while IFS=$'\t' read -r kind policy _; do
            case "$kind" in
            ValidatingAdmissionPolicy | ValidatingAdmissionPolicyBinding)
                act "delete the ${kind} ${policy}" kube delete "$kind" "$policy" --ignore-not-found ;;
            esac
        done < <(rendered_objects <"$TMP/rendered.yaml")
    fi
    if [ -f "$INSTALLED_MARKER" ]; then
        act "remove k3s (installed by this script)" "$ROOT/usr/local/bin/k3s-uninstall.sh"
    elif k3s_present; then
        say "k3s: not installed by this script; left in place"
    fi
    if [ -f "$UFW_MARKER" ]; then
        while read -r port cidr; do
            act "remove the ufw rule for ${port}/tcp from ${cidr}" ufw delete allow from "$cidr" to any port "$port" proto tcp
        done <"$UFW_MARKER"
    fi
    home="$ROOT$(operator_home)"
    for file in "$MODULES_FILE" "$SYSCTL_FILE" "$home/.kube/k3s.yaml" "$INSTALLED_MARKER" "$UFW_MARKER" \
        "$DATABASE_STATE_DIR/password" "$DATABASE_STATE_DIR/$DATABASE_URL_ID"; do
        [ ! -e "$file" ] || act "remove ${file#"$ROOT"}" rm -f -- "$file"
    done
    [ ! -d "$DATABASE_STATE_DIR" ] || act "remove ${DATABASE_STATE_DIR#"$ROOT"}" rmdir -- "$DATABASE_STATE_DIR"
    say "the kernel modules and sysctl values stay in force until the next reboot"
}

# --- The rendered instance ------------------------------------------------------------------------------------------
# One line per object: kind, name, namespace (kustomize writes metadata's own keys two spaces in).
rendered_objects() {
    awk '
        function flush() { if (kind != "") printf "%s\t%s\t%s\n", kind, name, ns; kind = ""; name = ""; ns = ""; meta = 0 }
        /^---$/ { flush(); next }
        /^kind: / { kind = $2; meta = 0; next }
        /^metadata:/ { meta = 1; next }
        /^[^ ]/ { meta = 0 }
        meta && /^  name: / && name == "" { name = $2 }
        meta && /^  namespace: / { ns = $2 }
        END { flush() }
    '
}

rendered_namespace() {
    local namespaces
    namespaces="$(rendered_objects <"$TMP/rendered.yaml" | awk -F'\t' '$3 != "" { print $3 }' | sort -u)"
    [ -n "$namespaces" ] || die "the instance kustomization sets no namespace"
    [ "$(printf '%s\n' "$namespaces" | wc -l)" -eq 1 ] || die "the instance kustomization renders more than one namespace: ${namespaces//$'\n'/ }"
    printf '%s\n' "$namespaces"
}

# The network policies first, then the configuration, then the rest: a pod never starts before its policy exists.
split_rendered() {
    : >"$TMP/1-policies.yaml" && : >"$TMP/2-config.yaml" && : >"$TMP/3-workloads.yaml"
    awk -v policies="$TMP/1-policies.yaml" -v config="$TMP/2-config.yaml" -v rest="$TMP/3-workloads.yaml" '
        function flush() {
            if (doc != "") { file = kind == "NetworkPolicy" ? policies : (kind == "ConfigMap" ? config : rest); printf "---\n%s", doc >> file }
            doc = ""; kind = ""
        }
        /^---$/ { flush(); next }
        /^kind: / { kind = $2 }
        { doc = doc $0 "\n" }
        END { flush() }
    ' "$TMP/rendered.yaml"
}

# Applies FILE when the cluster differs from it; returns 0 when it changed something.
apply_if_changed() {
    local file="$1" what="$2" status=0
    [ -s "$file" ] || return 1
    kube diff --server-side --field-manager="$FIELD_MANAGER" --force-conflicts -f "$file" >/dev/null 2>&1 || status=$?
    case "$status" in
    0)
        say "${what}: unchanged"
        return 1
        ;;
    1) act "apply ${what}" kube_apply "$file" ;;
    *) die "kubectl diff of ${what} failed (exit ${status}); run it by hand to read why" ;;
    esac
}

# --- Host ---------------------------------------------------------------------------------------------------------
check_host() {
    local os arch memory disk tool missing_tools=()
    os="$(uname -s)"
    [ "$os" = Linux ] || die "this script sets up a Linux server; this is ${os}" 69
    arch="$(uname -m)"
    case "$arch" in
    x86_64 | amd64) K3S_ARCH=amd64 K3S_BINARY_NAME=k3s ;;
    aarch64 | arm64) K3S_ARCH=arm64 K3S_BINARY_NAME=k3s-arm64 ;;
    *) die "no k3s binary for the architecture ${arch} here (amd64 and arm64 only)" 69 ;;
    esac
    if [ "$(id -u)" != 0 ]; then
        [ "$DRY" = 1 ] || die "run as root (sudo)" 77
        say "user: not root; a real run needs root (sudo)"
    fi
    [ "$UNINSTALL" = 0 ] || return 0
    memory="$(free -m | awk '/^Mem:/ { print $2 }')"
    [ "${memory:-0}" -ge "$MIN_MEMORY_MB" ] || die "memory ${memory:-unknown} MB is below the floor of ${MIN_MEMORY_MB} MB" 69
    HOST_MEMORY_MB="$memory"
    disk="$(df -Pk /var/lib | awk 'NR == 2 { print int($4 / 1024) }')"
    [ "${disk:-0}" -ge "$MIN_DISK_MB" ] || die "free disk under /var/lib ${disk:-unknown} MB is below the floor of ${MIN_DISK_MB} MB" 69
    for tool in curl sha256sum modprobe sysctl install cmp awk; do
        command -v "$tool" >/dev/null 2>&1 || missing_tools+=("$tool")
    done
    # kustomize fetches a remote base (a URL in the instance kustomization) with git.
    if grep -q '://' "$INSTANCE_DIR/kustomization.yaml" && ! command -v git >/dev/null 2>&1; then
        missing_tools+=(git)
    fi
    [ ${#missing_tools[@]} -eq 0 ] || die "missing commands: ${missing_tools[*]}" 69
    say "host: Linux ${K3S_ARCH}, ${memory} MB memory, ${disk} MB free under /var/lib"
}

# The bridge sysctls exist only once br_netfilter is loaded, before k3s is there; k3s loads the other modules it needs.
kernel_modules() {
    put_file "$MODULES_FILE" 0644 $'br_netfilter\n' || true
    if [ -d "$ROOT/sys/module/br_netfilter" ]; then
        say "module br_netfilter: loaded"
    else
        act "load the module br_netfilter" modprobe br_netfilter
    fi
}

sysctls() {
    local inotify key value current lines=""
    # Raised to the floor, never lowered: a host that allows more keeps its value.
    inotify="$(sysctl -n fs.inotify.max_user_instances 2>/dev/null || true)"
    [[ "$inotify" =~ ^[0-9]+$ ]] && [ "$inotify" -ge "$INOTIFY_INSTANCES_FLOOR" ] || inotify="$INOTIFY_INSTANCES_FLOOR"
    for pair in net.bridge.bridge-nf-call-iptables=1 net.bridge.bridge-nf-call-ip6tables=1 "fs.inotify.max_user_instances=${inotify}"; do
        key="${pair%%=*}" value="${pair#*=}"
        lines+="${key} = ${value}"$'\n'
        current="$(sysctl -n "$key" 2>/dev/null || true)"
        if [ "$current" = "$value" ]; then
            say "sysctl ${key}: ${value}"
        else
            act "set the sysctl ${key} to ${value} (now '${current}')" sysctl -qw "${key}=${value}"
        fi
    done
    put_file "$SYSCTL_FILE" 0644 "$lines" || true
}

k3s_config() {
    local label config
    config=$'# Written by deploy/kubernetes/single-node/bootstrap.sh.\nwrite-kubeconfig-mode: "0600"\nsecrets-encryption: true\ndisable:\n  - traefik\n  - servicelb\n'
    [ "$ALLOW_SWAP" = 0 ] || config+=$'kubelet-arg:\n  - fail-swap-on=false\n'
    if [ ${#NODE_LABELS[@]} -gt 0 ]; then
        config+=$'node-label:\n'
        for label in "${NODE_LABELS[@]}"; do config+="  - ${label}"$'\n'; done
    fi
    printf '%s' "$config"
}

release_url() { printf 'https://github.com/k3s-io/k3s/releases/download/%s/%s' "${K3S_VERSION//+/%2B}" "$1"; }

verify_k3s_binary() {
    local expected actual
    curl -fsSL "$(release_url "sha256sum-${K3S_ARCH}.txt")" -o "$TMP/sha256sum.txt"
    expected="$(awk -v name="$K3S_BINARY_NAME" '$2 == name { print $1 }' "$TMP/sha256sum.txt")"
    actual="$(sha256sum "$K3S_BIN" | awk '{ print $1 }')"
    [ -n "$expected" ] && [ "$expected" = "$actual" ] ||
        die "the k3s binary (${actual}) does not match the release checksum file (${expected:-no entry}); remove it with k3s-uninstall.sh"
    say "k3s binary: matches the release checksum file (${actual})"
}

install_k3s() {
    local script_sum
    if [ "$DRY" = 1 ]; then
        say "would download the k3s installer of ${K3S_VERSION} and record its checksum"
        say "would install k3s ${K3S_VERSION}, verify the binary against sha256sum-${K3S_ARCH}.txt of the release, then start it"
        return 0
    fi
    curl -fsSL "https://raw.githubusercontent.com/k3s-io/k3s/${K3S_VERSION}/install.sh" -o "$TMP/install.sh"
    script_sum="$(sha256sum "$TMP/install.sh" | awk '{ print $1 }')"
    say "k3s installer of ${K3S_VERSION}: sha256 ${script_sum}"
    install -d -m 0700 "$STATE_DIR"
    printf '%s %s\n' "$K3S_VERSION" "$script_sum" >"$INSTALLED_MARKER"
    INSTALL_K3S_VERSION="$K3S_VERSION" INSTALL_K3S_SKIP_START=true sh "$TMP/install.sh"
    verify_k3s_binary
    systemctl start k3s
}

k3s_server() {
    local running minor
    if k3s_present && [ ! -f "$INSTALLED_MARKER" ]; then
        running="$(k3s --version | awk 'NR == 1 { print $3 }')"
        say "k3s ${running}: already on this host, reused as it is (its configuration is never rewritten)"
        if [ -f "$K3S_CONFIG" ] && ! cmp -s "$K3S_CONFIG" <(k3s_config); then
            warn "${K3S_CONFIG#"$ROOT"} differs from what this script writes (secrets-encryption, traefik and servicelb off); read docs/deploy.md"
        fi
    else
        if put_file "$K3S_CONFIG" 0600 "$(k3s_config)" && k3s_present; then
            act "restart k3s to read its new configuration" systemctl restart k3s
        fi
        if k3s_present; then
            running="$(k3s --version | awk 'NR == 1 { print $3 }')"
            say "k3s ${running}: installed by this script"
            [ "$running" = "$K3S_VERSION" ] || warn "k3s ${running} runs, ${K3S_VERSION} was asked: this script does not upgrade k3s"
        else
            install_k3s
            running="$K3S_VERSION"
        fi
    fi
    [[ "$running" =~ ^v1\.([0-9]+)\. ]] && minor="${BASH_REMATCH[1]}" || minor=0
    [ "$minor" -ge "$K3S_MIN_MINOR" ] || die "k3s ${running} is older than 1.${K3S_MIN_MINOR}, which the admission policy needs" 69
    if [ "$DRY" = 0 ] || k3s_present; then
        kube wait --for=condition=Ready node --all --timeout=300s >/dev/null
    fi
}

iptables_mode() {
    local version legacy
    version="$(iptables --version 2>/dev/null || echo unknown)"
    case "$version" in
    *nf_tables*) say "iptables: nf_tables" ;;
    *legacy*) warn "iptables: legacy mode (${version}); k3s and the host's other rules must agree on one backend" ;;
    *) warn "iptables: could not read the mode (${version})" ;;
    esac
    if command -v iptables-legacy-save >/dev/null 2>&1; then
        legacy="$(iptables-legacy-save 2>/dev/null | grep -c '^-A' || true)"
        [ "${legacy:-0}" -eq 0 ] || warn "iptables: ${legacy} rules in the legacy tables beside nf_tables; packets meet both sets"
    fi
}

loopback_ports() {
    local ports drop
    ports="$(ss -Hltn 2>/dev/null | awk '$4 ~ /^127\./ { n = split($4, a, ":"); print a[n] }' | sort -un | tr '\n' ' ' || true)"
    say "CHECK k3s sets net.ipv4.conf.all.route_localnet=$(sysctl -n net.ipv4.conf.all.route_localnet 2>/dev/null || echo '?'); ports other stacks publish on 127.0.0.1: ${ports:-none}"
    if [ -n "$ports" ]; then
        drop="$(iptables -S 2>/dev/null | grep -c -- '-d 127.0.0.0/8.*-j DROP' || true)"
        if [ "${drop:-0}" -gt 0 ]; then
            say "CHECK a DROP rule keeps outside traffic off 127.0.0.0/8: present"
        else
            warn "no DROP rule for outside traffic to 127.0.0.0/8 was found; with route_localnet=1 check that those ports stay unreachable from outside"
        fi
    fi
}

firewall() {
    local cidr port status
    cidr="$(awk '/^cluster-cidr:/ { print $2 }' "$K3S_CONFIG" 2>/dev/null | tr -d '"' || true)"
    cidr="${cidr:-$POD_CIDR_DEFAULT}"
    status="$(ufw status 2>/dev/null | head -1 || true)"
    say "the API server (6443) and the kubelet (10250) listen on every interface; only a firewall keeps them from outside"
    if [ "$status" != "Status: active" ]; then
        warn "ufw is not active (${status:-not installed}): 6443 and 10250 are reachable from every network this host is on"
    fi
    for port in 6443 10250; do
        if ufw status 2>/dev/null | awk -v rule="${port}/tcp" -v from="$cidr" '$1 == rule && $NF == from { found = 1 } END { exit !found }'; then
            say "ufw: ${port}/tcp from ${cidr}: present"
        elif [ "$UFW" = 1 ]; then
            [ "$status" = "Status: active" ] || die "--ufw needs an active ufw" 69
            act "allow ${port}/tcp from the pod network ${cidr} in ufw" ufw allow from "$cidr" to any port "$port" proto tcp
            [ "$DRY" = 1 ] || { install -d -m 0700 "$STATE_DIR" && printf '%s %s\n' "$port" "$cidr" >>"$UFW_MARKER"; }
        else
            say "ufw rule to add (or pass --ufw): ufw allow from ${cidr} to any port ${port} proto tcp"
        fi
    done
}

operator_kubeconfig() {
    local home target
    home="$(operator_home)"
    target="$ROOT$home/.kube/k3s.yaml"
    if [ -f "$K3S_KUBECONFIG" ] && [ -f "$target" ] && cmp -s "$K3S_KUBECONFIG" "$target"; then
        say "${home}/.kube/k3s.yaml: unchanged"
    else
        act "copy the cluster's kubeconfig to ${home}/.kube/k3s.yaml (mode 0600)" install -D -m 0600 "$K3S_KUBECONFIG" "$target"
        [ "$DRY" = 1 ] || [ -z "${SUDO_USER:-}" ] || chown "$SUDO_USER": "$target" "$(dirname "$target")"
    fi
    OPERATOR_KUBECONFIG="${home}/.kube/k3s.yaml"
}

# --- The instance -------------------------------------------------------------------------------------------------
image() {
    if [ -n "$IMAGE_ARCHIVE" ]; then
        if k3s_present && k3s ctr -n k8s.io images ls -q 2>/dev/null | grep -Fxq "$IMAGE"; then
            say "image ${IMAGE}: present (an archive is not imported over it: give a new build a new tag)"
        else
            act "import ${IMAGE_ARCHIVE} into k3s" k3s ctr -n k8s.io images import "$IMAGE_ARCHIVE"
            [ "$DRY" = 1 ] || k3s ctr -n k8s.io images ls -q | grep -Fxq "$IMAGE" || die "the archive holds no image named ${IMAGE}"
        fi
    elif k3s_present && k3s crictl inspecti "$IMAGE" >/dev/null 2>&1; then
        say "image ${IMAGE}: present"
    elif [ "$DRY" = 1 ]; then
        say "would pull ${IMAGE}"
    else
        say "pull ${IMAGE}"
        k3s crictl pull "$IMAGE" >/dev/null || warn "could not pull ${IMAGE} here; the pods pull it with their own credentials, or fail"
    fi
}

# Sets RENDERED to 0 only in a dry run on a host with neither k3s nor kubectl yet, where nothing can render the instance.
render() {
    local images
    RENDERED=1
    if k3s_present; then
        kube kustomize "$INSTANCE_DIR" >"$TMP/rendered.yaml"
    elif command -v kubectl >/dev/null 2>&1; then
        kubectl kustomize "$INSTANCE_DIR" >"$TMP/rendered.yaml"
    else
        [ "$DRY" = 1 ] || die "k3s is not running, so the instance cannot be rendered"
        say "would render the instance with the kubectl of k3s, check its image, then create its namespace and Secrets and apply it"
        RENDERED=0
        return 0
    fi
    NAMESPACE="$(rendered_namespace)"
    images="$(grep -E '^[[:space:]]+(- )?image: ' "$TMP/rendered.yaml" | sed -E 's/^.*image: *//; s/"//g' | sort -u |
        grep -vFx "$DATABASE_IMAGE" || true)"
    [ "$images" = "$IMAGE" ] ||
        die "every container must run ${IMAGE} (the database's server runs ${DATABASE_IMAGE}); the instance kustomization renders: ${images//$'\n'/ } (set it with images: in that kustomization)" 65
    say "instance: namespace ${NAMESPACE}, image ${IMAGE}"
}

# One value of the rendered factory-config (kustomize writes a ConfigMap's data keys two spaces in), unquoted.
config_value() {
    awk -v key="  $1:" 'index($0, key) == 1 { value = substr($0, length(key) + 1); gsub(/[ "]/, "", value); print value; exit }' \
        "$TMP/rendered.yaml"
}

whole_number() { [[ "$1" =~ ^[0-9]+$ ]] && printf '%s' "$1" || printf '%s' "$2"; }

# The memory one large run reserves, in MB, from the run template's own annotation (Gi or Mi); 0 when it names none.
large_run_mb() {
    local value number
    value="$(awk '$1 == "teatree/large-run-memory:" { gsub(/"/, "", $2); print $2; exit }' "$TMP/rendered.yaml")"
    number="$(whole_number "${value%[GM]i}" 0)"
    case "$value" in
        *Gi) printf '%s' $((number * 1024)) ;;
        *Mi) printf '%s' "$number" ;;
        *) printf '0' ;;
    esac
}

# Report whether a single run fits. The governor measures how many can run at once.
run_capacity() {
    local room large_mb
    room=$((HOST_MEMORY_MB - MIN_MEMORY_MB))
    say "run pods: measured admission, ${room} MB above the host floor"
    if [ "$room" -lt "$RUN_POD_REQUEST_MB" ]; then
        warn "one run requests ${RUN_POD_REQUEST_MB} MB but only ${room} MB remain above the host floor"
    fi
    [ -n "$(config_value FACTORY_LARGE_RUN_PHASES)" ] || return 0
    large_mb="$(large_run_mb)"
    if [ "$large_mb" -eq 0 ]; then
        warn "large phases need a declared teatree/large-run-memory on the run template"
    elif [ "$room" -lt "$large_mb" ]; then
        warn "one large run reserves ${large_mb} MB but only ${room} MB remain above the host floor"
    else
        say "one large run reserves ${large_mb} MB"
    fi
}

# The policies that reach the API server name its address, and the kit's placeholder reaches nothing. On one node that
# address is the one endpoint of the cluster's own kubernetes Service: written in when it is that, else left to the
# instance. An instance that names its own address has no placeholder left, and keeps it.
api_server_address() {
    local endpoint address ports placeholder="${API_SERVER_PLACEHOLDER//./\\.}"
    grep -Eq "cidr: ${placeholder}\$" "$TMP/rendered.yaml" || return 0
    if ! k3s_present; then
        say "would write the API server's address, read from the cluster, into the policies that reach it"
        return 0
    fi
    endpoint="$(kube get endpoints kubernetes -n default \
        -o jsonpath='{.subsets[*].addresses[*].ip}{"|"}{.subsets[*].ports[*].port}' 2>/dev/null || true)"
    address="${endpoint%%|*}" ports="${endpoint#*|}"
    if [[ "$address" =~ ^[0-9]{1,3}(\.[0-9]{1,3}){3}$ ]] && [ "$ports" = "$API_SERVER_PORT" ]; then
        sed -E "s#cidr: ${placeholder}\$#cidr: ${address}/32#" "$TMP/rendered.yaml" >"$TMP/addressed.yaml"
        cat "$TMP/addressed.yaml" >"$TMP/rendered.yaml"
        say "the API server's address: ${address}/32, the one endpoint of the cluster's kubernetes Service"
    else
        warn "the API server's endpoint is not one IPv4 address on port ${API_SERVER_PORT} (read: ${endpoint:-nothing}):" \
            "the worker and the secret writer reach no API server until the instance names its address" \
            "(docs/deploy.md, Instance values)"
    fi
}

runs_the_database() {
    rendered_objects <"$TMP/rendered.yaml" | awk -F'\t' '$1 == "StatefulSet" && $2 == "postgres" { found = 1 } END { exit !found }'
}

adopt_database_password() {
    install -d -m 0700 "$DATABASE_STATE_DIR"
    (umask 077 && kube get secret "$DATABASE_SECRET_NAME" -n "$NAMESPACE" \
        -o go-template='{{index .data "password" | base64decode}}' >"$DATABASE_STATE_DIR/password")
}

# The cluster's own database server (the postgres component): its password Secret, and the URL the roles read. The
# values go from files to the cluster; neither is printed nor put on a command line.
database_secrets() {
    DATABASE_URL_FILE=""
    runs_the_database || return 0
    if [ ! -s "$DATABASE_STATE_DIR/password" ] && [ "$NAMESPACE_NEW" = 0 ] &&
        kube get secret "$DATABASE_SECRET_NAME" -n "$NAMESPACE" >/dev/null 2>&1; then
        # The server already runs with this password: keep it, so the server and the URL keep agreeing.
        act "copy the password of the Secret ${DATABASE_SECRET_NAME} to ${DATABASE_STATE_DIR#"$ROOT"}" adopt_database_password
    fi
    if [ ! -s "$DATABASE_STATE_DIR/password" ] || [ ! -s "$DATABASE_STATE_DIR/$DATABASE_URL_ID" ]; then
        act "write the control database's password and URL under ${DATABASE_STATE_DIR#"$ROOT"} (mode 0600)" \
            "$KIT_DIR/components/postgres/database-credentials.sh" "$DATABASE_STATE_DIR"
    fi
    DATABASE_URL_FILE="$DATABASE_STATE_DIR/$DATABASE_URL_ID"
    if [ "$DRY" = 1 ] && { [ "$NAMESPACE_NEW" = 1 ] || [ ! -s "$DATABASE_STATE_DIR/password" ]; }; then
        say "would create the Secret ${DATABASE_SECRET_NAME} from that password"
    else
        (umask 077 && kube create secret generic "$DATABASE_SECRET_NAME" -n "$NAMESPACE" \
            --from-file=password="$DATABASE_STATE_DIR/password" --dry-run=client -o yaml >"$TMP/database-secret.yaml")
        apply_if_changed "$TMP/database-secret.yaml" "the Secret ${DATABASE_SECRET_NAME}" || true
    fi
}

secrets() {
    local file name size mounted args=()
    mounted="$(grep -E '^[[:space:]]+(- )?key: ' "$TMP/rendered.yaml" | sed -E 's/^.*key: *//' | sort -u)"
    for file in "$SECRETS_DIR"/* "$SECRETS_DIR"/.[!.]*; do
        [ -e "$file" ] || continue
        name="${file##*/}"
        if [ ! -f "$file" ] || [[ ! "$name" =~ ^[-._a-zA-Z0-9]+$ ]]; then
            warn "secrets: ${name} skipped (not a regular file named by a secret id)"
            continue
        fi
        size="$(wc -c <"$file" | tr -d ' ')"
        say "secrets: ${name} (${size} bytes)"
        grep -Fxq "$name" <<<"$mounted" || warn "secrets: no container of this instance mounts ${name}"
        args+=("--from-file=${name}=${file}")
    done
    if [ -e "$SECRETS_DIR/$DATABASE_URL_ID" ]; then
        say "secrets: ${DATABASE_URL_ID} names the instance's own database server"
    elif [ -n "$DATABASE_URL_FILE" ] && [ -s "$DATABASE_URL_FILE" ]; then
        say "secrets: ${DATABASE_URL_ID} names the cluster's database server (${DATABASE_STATE_DIR#"$ROOT"})"
        args+=("--from-file=${DATABASE_URL_ID}=${DATABASE_URL_FILE}")
    elif [ -n "$DATABASE_URL_FILE" ]; then
        say "would add ${DATABASE_URL_ID}, the cluster's database server, to the Secret ${FACTORY_SECRETS_NAME}"
    else
        warn "secrets: no ${DATABASE_URL_ID}: every role refuses its first query until the instance names its database"
    fi
    if [ "$NAMESPACE_NEW" = 1 ] && [ "$DRY" = 1 ]; then
        say "would create the Secret ${FACTORY_SECRETS_NAME} from ${#args[@]} files"
    else
        # Only file paths reach a command line; the values go from the files to the cluster without passing through here.
        (umask 077 && kube create secret generic "$FACTORY_SECRETS_NAME" -n "$NAMESPACE" ${args[@]+"${args[@]}"} \
            --dry-run=client -o yaml >"$TMP/factory-secrets.yaml")
        apply_if_changed "$TMP/factory-secrets.yaml" "the Secret ${FACTORY_SECRETS_NAME} (${#args[@]} keys)" || true
    fi
    # The secret writer patches these and never creates them, so they are made empty once and never applied again.
    grep -oE "${PERSONAL_SECRETS_PREFIX}[a-z0-9-]+|${SET_UP_SECRETS_NAME}" "$TMP/rendered.yaml" | sort -u >"$TMP/written.txt"
    while read -r name; do
        if [ "$NAMESPACE_NEW" = 0 ] && kube get secret "$name" -n "$NAMESPACE" >/dev/null 2>&1; then
            say "Secret ${name}: present"
        else
            act "create the empty Secret ${name}" kube create secret generic "$name" -n "$NAMESPACE"
        fi
    done <"$TMP/written.txt"
}

worker_kubectl() { kube -n "$NAMESPACE" "$@"; }
wait_for_rollout() { kube rollout status "$1" -n "$NAMESPACE" --timeout="$ROLLOUT_TIMEOUT"; }

apply_changed_instance() {
    local config_changed=0 deployment
    apply_if_changed "$TMP/1-policies.yaml" "the network policies" || true
    apply_if_changed "$TMP/2-config.yaml" "the configuration" && config_changed=1
    apply_if_changed "$TMP/3-workloads.yaml" "the workloads" || true
    [ "$config_changed" = 1 ] || return 0
    while read -r deployment; do
        act "restart ${deployment}, which reads the changed configuration" \
            kube rollout restart "deployment/${deployment}" -n "$NAMESPACE"
    done <"$TMP/deployments.txt"
}

apply_instance() {
    local deployment
    split_rendered
    rendered_objects <"$TMP/rendered.yaml" | awk -F'\t' '$1 == "Deployment" { print $2 }' >"$TMP/deployments.txt"
    if [ "$NAMESPACE_NEW" = 1 ]; then
        [ ! -s "$TMP/1-policies.yaml" ] || act "apply the network policies" kube_apply "$TMP/1-policies.yaml"
        [ ! -s "$TMP/2-config.yaml" ] || act "apply the configuration" kube_apply "$TMP/2-config.yaml"
        [ ! -s "$TMP/3-workloads.yaml" ] || act "apply the workloads" kube_apply "$TMP/3-workloads.yaml"
    elif [ "$DRY" = 1 ]; then
        apply_changed_instance
    else
        roll_worker apply_changed_instance
    fi
    while read -r deployment; do
        if [ "$DRY" = 1 ]; then
            say "deployment/${deployment}: its rollout is not waited for in a dry run"
        else
            wait_for_rollout "deployment/${deployment}"
        fi
    done <"$TMP/deployments.txt"
}

namespace() {
    NAMESPACE_NEW=1
    if k3s_present && kube get namespace "$NAMESPACE" >/dev/null 2>&1; then
        NAMESPACE_NEW=0
        say "namespace ${NAMESPACE}: present"
    else
        act "create the namespace ${NAMESPACE}" kube create namespace "$NAMESPACE"
    fi
}

check_host
if [ "$UNINSTALL" = 1 ]; then
    uninstall
    exit 0
fi
kernel_modules
sysctls
k3s_server
iptables_mode
loopback_ports
firewall
operator_kubeconfig
image
render
if [ "$RENDERED" = 1 ]; then
    run_capacity
    api_server_address
    namespace
    database_secrets
    secrets
    apply_instance
    if rendered_objects <"$TMP/rendered.yaml" | awk -F'\t' '$1 == "Service" && $2 == "admin" { found = 1 } END { exit !found }'; then
        say "the admin: KUBECONFIG=${OPERATOR_KUBECONFIG} kubectl port-forward -n ${NAMESPACE} service/admin 8000:8000, then http://localhost:8000/"
        say "the first sign-in: append the path that 'kubectl exec -it -n ${NAMESPACE} deploy/admin -c admin -- t3 teatree operators sign-in-link' prints (invite the admin first: 't3 teatree operators invite <handle>' in the same way)"
    fi
fi
say "done"
