#!/usr/bin/env bash
# The deploy smoke's checks against a running instance, one per call.
#
#   scripts/ci/deploy-smoke.sh admin|worker|run|admission|network|snapshot|dump
#
# KUBECTL is the kubectl command (default kubectl), NAMESPACE the instance's namespace (default teatree), IMAGE the
# runtime image, which the network probes run. A probe reaches 1.1.1.1 on 443 directly; the control probe runs in a
# namespace no policy covers, so a refused probe means a policy refused it, not a network that is down.
set -euo pipefail

read -r -a kubectl <<<"${KUBECTL:-kubectl}"
namespace="${NAMESPACE:-teatree}"
control_namespace="smoke-control"
outside="https://1.1.1.1/"

k() { "${kubectl[@]}" -n "$namespace" "$@"; }

admin() {
  local port=18000 code="" forward
  k port-forward service/admin "$port:8000" >/dev/null 2>&1 &
  forward=$!
  for _ in $(seq 1 30); do
    code="$(curl -s -o /dev/null -w '%{http_code}' "http://localhost:$port/login/" || true)"
    [ "$code" = 200 ] && break
    sleep 2
  done
  kill "$forward" 2>/dev/null || true
  if [ "$code" != 200 ]; then
    echo "::error::the admin answered ${code:-nothing} on /login/ through a port-forward, not 200"
    return 1
  fi
  echo "admin: /login/ answered 200 through a port-forward"
}

worker() {
  k wait --for=condition=Ready pod -l app.kubernetes.io/component=worker --timeout=300s
  k exec deploy/worker -c worker -- t3 worker status
}

run() {
  k exec deploy/worker -c worker -- python /src/scripts/ci/deploy_smoke.py run
  for _ in $(seq 1 30); do
    [ -z "$(k get jobs -o name)" ] && echo "run: its Job is deleted" && return 0
    sleep 2
  done
  echo "::error::the run's Job is still there after the run: $(k get jobs -o name | tr '\n' ' ')"
  return 1
}

admission() {
  k exec deploy/worker -c worker -- python /src/scripts/ci/deploy_smoke.py admission
}

# Prints what a command says in a new pod of a component. The pod is created, waited for and read, so one that ends
# before an attach still has its answer read.
in_pod() {
  local in="$1" component="$2" name phase=""
  shift 2
  name="probe-$component-$RANDOM"
  "${kubectl[@]}" -n "$in" run "$name" --image="$IMAGE" --image-pull-policy=IfNotPresent --restart=Never \
    --labels="app.kubernetes.io/name=teatree,app.kubernetes.io/component=$component" \
    --command -- "$@" >/dev/null
  for _ in $(seq 1 60); do
    phase="$("${kubectl[@]}" -n "$in" get pod "$name" -o jsonpath='{.status.phase}')"
    case "$phase" in Succeeded | Failed) break ;; esac
    sleep 2
  done
  "${kubectl[@]}" -n "$in" logs "$name"
  "${kubectl[@]}" -n "$in" delete pod "$name" --wait=false >/dev/null
}

# Prints what curl got: an HTTP code, or 000 when no connection was made. Extra arguments go to curl.
probe() {
  local in="$1" component="$2" format="$3"
  shift 3
  in_pod "$in" "$component" curl -sk -o /dev/null -w "$format" --max-time 10 "$@"
}

# The same for a run pod that asks straight out. Its network rules follow a new pod by a moment, longer on a busy host,
# so it asks until it is refused, for at most a minute.
straight_out() {
  # shellcheck disable=SC2016 # the pod's shell expands it
  in_pod "$namespace" agent-run sh -c '
    for _ in $(seq 12); do
      code=$(curl -sk -o /dev/null -w "%{http_code}" --max-time 5 "$0")
      [ "$code" = 000 ] && break
      sleep 5
    done
    printf %s "$code"' "$outside"
}

control() {
  "${kubectl[@]}" get namespace "$control_namespace" >/dev/null 2>&1 ||
    "${kubectl[@]}" create namespace "$control_namespace" >/dev/null
  probe "$control_namespace" smoke-control '%{http_code}' "$outside"
}

network() {
  local reached direct listed unlisted
  reached="$(control)"
  direct="$(straight_out)"
  listed="$(probe "$namespace" agent-run '%{http_connect}' -x http://egress-proxy:3128 https://api.anthropic.com/)"
  unlisted="$(probe "$namespace" agent-run '%{http_connect}' -x http://egress-proxy:3128 https://example.com/)"
  echo "control pod straight out: ${reached}; run pod straight out: ${direct};" \
    "run pod through the proxy to an allowlisted host: ${listed}; to another host: ${unlisted}"
  [ "$reached" != 000 ] || { echo "::error::the control probe reached nothing: the check judges nothing"; return 1; }
  [ "$direct" = 000 ] || { echo "::error::a run pod reached the internet without the proxy"; return 1; }
  [ "$listed" = 200 ] || { echo "::error::the proxy refused an allowlisted host"; return 1; }
  [ "$unlisted" != 200 ] || { echo "::error::the proxy let a host through that is not allowlisted"; return 1; }
}

# What a second, idempotent apply must leave untouched: each workload's generation and every other object's version.
snapshot() {
  k get deployments -o jsonpath='{range .items[*]}Deployment/{.metadata.name} {.metadata.generation}{"\n"}{end}'
  k get configmaps,secrets,networkpolicies,roles,rolebindings,serviceaccounts,podtemplates,services,pvc \
    -o jsonpath='{range .items[*]}{.kind}/{.metadata.name} {.metadata.resourceVersion}{"\n"}{end}'
  "${kubectl[@]}" get validatingadmissionpolicies,validatingadmissionpolicybindings \
    -o jsonpath='{range .items[*]}{.kind}/{.metadata.name} {.metadata.generation}{"\n"}{end}'
}

# What a failed run leaves to read: never fails itself.
dump() {
  k get pods,jobs,events -o wide || true
  for deployment in admin worker; do
    k logs "deployment/$deployment" --all-containers --tail=300 || true
  done
  k logs statefulset/postgres --tail=100 || true
}

case "${1:-}" in
admin | worker | run | admission | network | snapshot | dump) "$1" ;;
*)
  echo "usage: deploy-smoke.sh admin|worker|run|admission|network|snapshot|dump" >&2
  exit 64
  ;;
esac
