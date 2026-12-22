#!/bin/bash
# A successor worker pod gets ready only once the serving worker yields it the worker locks, so every worker change
# goes through roll_worker. The caller defines worker_kubectl (kubectl in the namespace) and wait_for_rollout.

# shellcheck disable=SC2016 # kubectl binds the template variables.
worker_pods_report='{{range .items}}{{if not .metadata.deletionTimestamp}}{{$pod := .metadata.name}}'
# shellcheck disable=SC2016 # kubectl binds the template variables.
worker_pods_report+='{{$phase := .status.phase}}{{$owner := ""}}{{range .metadata.ownerReferences}}{{$owner = .name}}{{end}}'
# shellcheck disable=SC2016 # kubectl binds the template variables.
worker_pods_report+='{{range .status.containerStatuses}}{{if eq .name "worker"}}{{$phase}}{{"\t"}}{{$pod}}{{"\t"}}'
# shellcheck disable=SC2016 # kubectl binds the template variables.
worker_pods_report+='{{.ready}}{{"\t"}}{{$owner}}{{"\n"}}{{end}}{{end}}{{end}}{{end}}'
worker_revision_path='{.metadata.annotations.deployment\.kubernetes\.io/revision}'

worker_pods() {
  worker_kubectl get pods -l app.kubernetes.io/name=teatree,app.kubernetes.io/component=worker \
    -o "go-template=$worker_pods_report"
}

# Prints the ready worker pod and its replica set; awk reads the whole report so kubectl never writes to a closed pipe.
serving_worker() {
  worker_pods | awk -F '\t' '!found && $1 == "Running" && $3 == "true" { print $2 "\t" $4; found = 1 }'
}

started_successor() {
  worker_pods | awk -F '\t' -v serving="$1" '!found && $1 == "Running" && $2 != serving { print $2; found = 1 }'
}

# The revision of the worker's current pod template, read once the deployment controller has seen its latest change.
current_worker_revision() {
  local generation observed revision tries=0
  while IFS=$'\t' read -r generation observed revision < <(
    worker_kubectl get deployment worker \
      -o "jsonpath={.metadata.generation}{\"\t\"}{.status.observedGeneration}{\"\t\"}$worker_revision_path"
  ) && [ "${observed:-0}" -lt "$generation" ]; do
    tries=$((tries + 1))
    [ "$tries" -lt 60 ] || return 1
    sleep 1
  done
  [ -n "$revision" ] && printf '%s\n' "$revision"
}

# The serving worker keeps its locks until its successor runs, and takes them back if the successor never gets ready.
hand_worker_over() {
  local serving=$1 successor="" tries=0
  until successor=$(started_successor "$serving") && [ -n "$successor" ]; do
    tries=$((tries + 1))
    [ "$tries" -lt 60 ] || { echo "STOP: no successor worker pod started beside $serving" >&2; return 1; }
    sleep 5
  done
  worker_kubectl exec "$serving" -c worker -- kill -USR1 1 || return 1
  wait_for_rollout deploy/worker && return 0
  worker_kubectl exec "$serving" -c worker -- kill -USR2 1 ||
    echo "the serving worker $serving could not be told to take its locks back" >&2
  return 1
}

# Runs the change, then hands the worker over when the serving pod no longer runs the worker's current template.
roll_worker() {
  # A bare return inside the upgrade's exit trap would answer the status the trap caught, so each return is explicit.
  "$@" || return $?
  local serving="" replica_set="" current
  IFS=$'\t' read -r serving replica_set < <(serving_worker) || :
  [ -n "$serving" ] || return 0
  current=$(current_worker_revision) || { echo "STOP: the worker's current revision could not be read" >&2; return 1; }
  [ "$(worker_kubectl get replicaset "$replica_set" -o "jsonpath=$worker_revision_path")" != "$current" ] || return 0
  hand_worker_over "$serving"
}
