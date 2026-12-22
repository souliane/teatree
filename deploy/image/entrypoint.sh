#!/usr/bin/env bash
# The teatree image's entrypoint. One image; each container runs the role FACTORY_ROLE names (teatree.deploy_roles):
#   init            one-shot preparation of the shared volumes and the control database, then exits 0
#   wait-for-init   a pod's init container: returns once this release's init has left its marker
#   admin           the admin and dashboard under gunicorn
#   secret-writer   the one writer of a person's own secrets, on a unix socket
#   worker          the loop cadence owner; it places each agent run in a pod of its own
#   forge-writer    the one process that sends forge writes, on a unix socket the other roles reach
#   agent-run       one agent run: seeds its home, serves one signed run, exits
#   egress-proxy    the allowlist proxy the run pods reach the internet through
#   slack-listener  the Slack Socket Mode receiver
#   mcp             the MCP server over HTTP
#   webhook-receiver the public receiver of signed forge deliveries, for the forges FACTORY_WEBHOOK_FORGES names
#
# Secrets are files under FACTORY_SECRET_DIR, read at each use; a role whose secrets are absent still starts and the
# reader names what is missing. Credentials are never taken from this environment, with one exception: the model
# credential (ANTHROPIC_API_KEY or CLAUDE_CODE_OAUTH_TOKEN) is billing, not identity, and passes through untouched;
# each dispatch picks which one a run uses (teatree.agents.credential_policy).
set -euo pipefail

ROLE="${FACTORY_ROLE:?FACTORY_ROLE names the role this container runs}"
python -P -m teatree.deploy_roles check "$ROLE" || exit 64
# A misspelled FACTORY_DEPLOYMENT_MODE stops every role here instead of running as company (teatree.deployment_mode).
python -P -m teatree.deployment_mode check || exit 64

SRC_DIR="${FACTORY_SRC_DIR:-/src}"
DATA_DIR="$HOME/.local/share/teatree"
HEALTH_DIR="${T3_WORKER_HEALTH_DIR:-$DATA_DIR}"
BOOT_MARKER="$DATA_DIR/boot-latest"
HEALTH_BOOT_MARKER="$HEALTH_DIR/boot-latest"
SETUP_FAILED_MARKER="$DATA_DIR/factory-setup-failed"
SKILLS_READY_MARKER="$DATA_DIR/skills/ready"
SETUP_OUTCOME="$DATA_DIR/skills/setup-outcome"

# A forge token inherited from the environment would bypass the store every identity is resolved through.
unset GITLAB_TOKEN GH_TOKEN

# The roles that load the Django settings and read secrets; a run pod, the proxy and the init wait do neither.
case "$ROLE" in
    agent-run | egress-proxy | wait-for-init) ;;
    *)
        # A long-running process with DEBUG on grows its query log without bound; a person may still opt in.
        export FACTORY_DEBUG="${FACTORY_DEBUG:-0}"
        if [ ! -d "${FACTORY_SECRET_DIR:-}" ]; then
            echo "entrypoint: WARN ${ROLE}: no secrets are mounted (FACTORY_SECRET_DIR='${FACTORY_SECRET_DIR:-}'); every secret this role reads is absent" >&2
        fi
        # A setup recorded as personal refuses to start without its mode, and any role with a mode the record disagrees
        # with (teatree.deployment_mode_record); a role with no control database starts as before.
        python -P -m teatree.deployment_mode_record check || exit 64
        ;;
esac

# --- The git guard ------------------------------------------------------------------------------------------------
# Init and admin run git over volumes the worker writes, and the worker over checkouts its run pods write, so no hook
# or command a repository there names may run. The manifests give them the guard; the role refuses to start without
# it, before any git or t3 call.
git_guard_refused() {
    echo "entrypoint: FATAL ${ROLE} refusing to start: the git guard is not in force: $1." >&2
    exit 1
}

require_git_guard() {
    local hooks="${GIT_CONFIG_VALUE_1:-}" git_path
    if [ "${GIT_CONFIG_COUNT:-}" != 2 ] || [ "${GIT_CONFIG_KEY_0:-}" != core.fsmonitor ] || [ "${GIT_CONFIG_VALUE_0:-}" != false ] ||
        [ "${GIT_CONFIG_KEY_1:-}" != core.hooksPath ] || [[ "$hooks" != /* ]]; then
        git_guard_refused "GIT_CONFIG is not exactly core.fsmonitor=false and an absolute core.hooksPath"
    fi
    [ "${DJANGO_SETTINGS_MODULE:-}" = teatree.settings ] ||
        git_guard_refused "DJANGO_SETTINGS_MODULE is not teatree.settings, which the wrapper hands the credential helper"
    [ -d "$hooks" ] || git_guard_refused "core.hooksPath ${hooks} is not a directory"
    [ -z "$(find "$hooks" -mindepth 1 -print -quit)" ] || git_guard_refused "core.hooksPath ${hooks} holds a file"
    [ -z "$(find "$hooks" -maxdepth 0 -perm /222 -print -quit)" ] || git_guard_refused "core.hooksPath ${hooks} has a write bit"
    git_path="$(command -v git)" || git_guard_refused "no git on PATH"
    [[ "$git_path" != "$HOME"/* ]] || git_guard_refused "the git on PATH, ${git_path}, is under the home the worker can write"
    echo "entrypoint: git guard in force: core.fsmonitor=false core.hooksPath=${hooks} git=${git_path}"
}

# --- The metadata guard -------------------------------------------------------------------------------------------
# A role a model-driven shell can reach must not reach a cloud metadata server, which hands out the node's token.
# FACTORY_METADATA_GUARD=off accepts that exposure in so many words; any other value refuses a reachable one.
require_metadata_refused() {
    if [ "${FACTORY_METADATA_GUARD:-}" = off ]; then
        echo "entrypoint: WARN ${ROLE}: FACTORY_METADATA_GUARD=off, the metadata server is not checked" >&2
        return 0
    fi
    local verdict
    # Python's start plus the probe's own 3 s connect timeout, so a silently dropped connection still reports closed.
    if verdict="$(timeout 10s python -P -m teatree.agent_sandbox.self_check --metadata-only)"; then
        echo "entrypoint: ${ROLE}: ${verdict}"
    else
        if [ "$?" -eq 124 ]; then
            verdict="the metadata probe timed out before it could determine the outcome"
        fi
        echo "entrypoint: FATAL ${ROLE}: ${verdict:-the metadata check could not run}" >&2
        exit 1
    fi
}

# --- Boot markers ---------------------------------------------------------------------------------------------------
# One generation per image: the worker pins it at start, so a new release's init fences the previous worker's heartbeat.
image_generation() {
    printf '%s\n%s\n' "${FACTORY_GENERATION:-}" "${FACTORY_IMAGE_REF:-}" | sha256sum | cut -c1-32
}

# The fields teatree.loops.worker_health and the box probe read. No command output, path or secret is written here.
write_boot() (
    local status="$1" stage="$2" cause="$3" missing="${4:-}" tmp marker
    umask 077
    case "$status:$stage:$cause" in
        pending:preflight:starting | ready:ready:ready | failed:preflight:command-failed | failed:secrets:command-failed | \
            failed:setup:command-failed | failed:setup:setup-failed | failed:setup:missing-skills | \
            failed:db:command-failed | failed:seed:command-failed | failed:config:command-failed) ;;
        *) return 1 ;;
    esac
    [[ "$missing" =~ ^[a-zA-Z0-9_-]+(,[a-zA-Z0-9_-]+)*$|^$ ]] || missing=""
    [ "${#missing}" -le 500 ] || missing=""
    mkdir -p "$DATA_DIR" "$HEALTH_DIR" || return 1
    for marker in "$HEALTH_BOOT_MARKER" "$BOOT_MARKER"; do
        tmp="$marker.tmp.$$"
        printf 'status=%s\nstage=%s\ncause=%s\nmissing=%s\ngeneration=%s\n' \
            "$status" "$stage" "$cause" "$missing" "$BOOT_GENERATION" >"$tmp" || return 1
        chmod 600 "$tmp" && mv -f "$tmp" "$marker" || return 1
    done
    # The boot's own row in the factory telemetry ledger (teatree.core.telemetry), which the dashboard reads.
    [ "$status" != pending ] || return 0
    local day severity=error
    day="$(date -u +%Y-%m-%d)"
    [ "$status" != ready ] || severity=info
    mkdir -p "$DATA_DIR/otel" || return 1
    printf '{"epoch":%s,"kind":"boot","cause":"%s","severity":"%s","count":1,"incident_id":"%s"}\n' \
        "$(date -u +%s)" "$cause" "$severity" "$(printf '%s' "boot:$cause" | sha256sum | cut -c1-16)" \
        >>"$DATA_DIR/otel/factory-$day.jsonl" || true
)

finish_init_boot() {
    local status="$1"
    if [ "$status" -ne 0 ]; then
        write_boot failed "$BOOT_STAGE" command-failed || true
    elif [ "$BOOT_FAILED" -eq 0 ]; then
        write_boot ready ready ready || true
    fi
}

# Ready, or failed only at the agent-home stage (the admin still starts; the worker refuses on its own).
this_release_booted() {
    local snapshot
    [ -r "$HEALTH_BOOT_MARKER" ] || return 1
    snapshot="$(<"$HEALTH_BOOT_MARKER")"
    grep -qx "generation=$1" <<<"$snapshot" || return 1
    grep -qx 'status=ready' <<<"$snapshot" && return 0
    grep -qx 'stage=setup' <<<"$snapshot" && grep -qxE 'cause=(setup-failed|missing-skills)' <<<"$snapshot"
}

# --- The control database and the factory's identity ---------------------------------------------------------------
# The init stages run in one Python process; its exit status 71-75 names the stage that refused (boot_converge).
converge() {
    local status=0
    python -P -u -m teatree boot_converge "$@" || status=$?
    case "$status" in
        0) return 0 ;;
        71) BOOT_STAGE=db ;;
        72) BOOT_STAGE=secrets ;;
        73) BOOT_STAGE=seed ;;
        74) BOOT_STAGE=config ;;
        75) BOOT_STAGE=setup ;;
    esac
    echo "entrypoint: the $* stage refused (exit status $status); the reason is above" >&2
    return "$status"
}

# Every process a role starts commits as the identity the factory's database stores. An empty one stops only the
# worker (`--refuse-unset`), whose runs' uncommitted work is committed as it; any other role warns and starts.
export_commit_identity() {
    local exports
    exports="$(python -P -m teatree.core.push.factory_commit_identity export "$@")"
    eval "$exports"
}

# --- Agent runs -----------------------------------------------------------------------------------------------------
# The worker signs each run it hands over; init makes the key pair once, the worker refuses to start without it and
# makes the run sockets directory, leaving the folders of runs whose pods outlived the worker before it.
require_agent_sandbox() {
    if ! python -P -m teatree.agent_sandbox.trust --check; then
        echo "entrypoint: FATAL worker refusing to start: the run signing key is missing. Re-run init, which makes it." >&2
        exit 1
    fi
    python -P -m teatree.agent_sandbox.run_directories
}

init_role() {
    BOOT_STAGE=preflight
    BOOT_FAILED=0
    BOOT_GENERATION="$(image_generation)"
    trap 'finish_init_boot "$?"' EXIT
    write_boot pending preflight starting

    # HOME is one volume the credentialed roles share; init is its only writer and the others start after it.
    git config --global init.defaultBranch main
    git config --global --replace-all --fixed-value safe.directory "$SRC_DIR" "$SRC_DIR"
    # The caches would grow on the HOME volume across every release, so ~/.cache points into the container's layer.
    if [ ! -L "$HOME/.cache" ]; then
        [ ! -e "$HOME/.cache" ] || mv "$HOME/.cache" "$HOME/.cache.before-link-$(date +%s)"
        ln -s /var/cache/factory "$HOME/.cache"
    fi
    python -P -m teatree.django_secret_key ensure
    python -P -m teatree.agent_sandbox.trust

    BOOT_STAGE=db
    converge prepare
    # The first init records the instance's mode; changing it later is the admin verb `deployment_mode change`.
    python -P -m teatree deployment_mode record || exit 64
    BOOT_STAGE=secrets
    converge secrets

    # The agent home (skills, the t3 plugin) writes skills/ready only when every mandatory step passed. Kubernetes
    # retries a failed init container, so a half-wired home stops here; elsewhere the admin still starts.
    BOOT_STAGE=setup
    rm -f "$SETUP_OUTCOME"
    if converge agent-home; then
        rm -f "$SETUP_FAILED_MARKER"
        python -P -m teatree.agent_sandbox.home stage
    else
        local cause="setup-failed" missing=""
        if [ -r "$SETUP_OUTCOME" ] && grep -qx 'status=missing-skills' "$SETUP_OUTCOME"; then
            cause="missing-skills"
            missing="$(sed -n 's/^missing=//p' "$SETUP_OUTCOME" | head -1)"
        fi
        write_boot failed setup "$cause" "$missing" || true
        BOOT_FAILED=1
        printf '%s the agent-home stage did not complete\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" >"$SETUP_FAILED_MARKER"
        if [ -n "${KUBERNETES_SERVICE_HOST:-}" ]; then
            echo "factory-init: FATAL the agent-home stage did not complete; fix the FATAL step above, Kubernetes retries this init." >&2
            exit 75
        fi
        echo "factory-init: WARN the agent-home stage did not complete; the admin starts, the worker refuses until a boot passes it." >&2
    fi

    BOOT_STAGE=db
    converge model-lane
    BOOT_STAGE=seed
    converge settle
    converge verify --release "$BOOT_GENERATION" ||
        echo "factory-init: WARN the critical-workflow check did not run (the reason is above); the release starts" >&2
    if ! command -v prek >/dev/null 2>&1; then
        echo "factory-init: FATAL prek is not on PATH; worktree provisioning would refuse every repository with hooks. Rebuild the image from the committed lockfile." >&2
        exit 1
    fi
    echo "factory-init: complete"
}

worker_role() {
    local snapshot prefix=$'status=ready\nstage=ready\ncause=ready\nmissing=\ngeneration='
    require_git_guard
    require_metadata_refused
    require_agent_sandbox
    if [ -f "$SETUP_FAILED_MARKER" ] || [ "$(cat "$SKILLS_READY_MARKER" 2>/dev/null)" != v1 ]; then
        echo "entrypoint: FATAL worker refusing to start: the agent-home stage of the last init did not pass; read the FATAL line of the init log." >&2
        exit 1
    fi
    # One read of one file: separate reads could straddle init's atomic replacement and pin a new generation.
    [ -r "$HEALTH_BOOT_MARKER" ] || { echo "entrypoint: FATAL worker refusing to start: no init marker" >&2; exit 1; }
    snapshot="$(<"$HEALTH_BOOT_MARKER")"
    if [[ "$snapshot" != "$prefix"* ]] || [[ ! "${snapshot#"$prefix"}" =~ ^[0-9a-f]{32}$ ]]; then
        echo "entrypoint: FATAL worker refusing to start: the last init left no complete ready marker" >&2
        exit 1
    fi
    export T3_WORKER_HEALTH_GENERATION="${snapshot#"$prefix"}"
    # Fills a blank identity from the factory's forge account when its token was stored after init.
    converge identity
    export_commit_identity --refuse-unset
    exec t3 worker run
}

case "$ROLE" in
agent-run)
    exec python -P -m teatree.agent_sandbox.run_boot
    ;;
egress-proxy)
    exec squid -N -f "$SRC_DIR/deploy/image/egress/squid.conf"
    ;;
forge-writer)
    control="$(python -P -m teatree.deploy_roles gunicorn-control "$ROLE")"
    # It signs nothing, so it gets a key of its own per start instead of one on a shared volume.
    FACTORY_SECRET_KEY="$(head -c 32 /dev/urandom | od -An -tx1 | tr -d ' \n')" \
        exec python -P -m gunicorn --workers 1 --threads 4 --umask 007 "$control" \
        --bind "unix:${FACTORY_FORGE_WRITER_SOCKET:?FACTORY_FORGE_WRITER_SOCKET names the socket the writer serves}" \
        teatree.forge_writer.wsgi:application
    ;;
secret-writer)
    exec python -P -m teatree.secret_writer serve
    ;;
wait-for-init)
    release="$(image_generation)"
    until this_release_booted "$release"; do
        echo "wait-for-init: waiting for this release's init"
        sleep 5
    done
    ;;
init)
    require_git_guard
    init_role
    ;;
admin)
    require_git_guard
    require_metadata_refused
    export_commit_identity
    # The worker's reclaim waits for this pod's process table, answered from here until the pod ends.
    python -P -m teatree.core.cleanup.venue_table_publisher &
    python -P -m teatree collectstatic --noinput --verbosity 0
    control="$(python -P -m teatree.deploy_roles gunicorn-control "$ROLE")"
    # The pod's own network namespace: its Service and network policy decide who reaches the port.
    exec python -P -m gunicorn --config python:teatree.admin_gunicorn "$control" \
        --bind "0.0.0.0:$(python -P -m teatree.admin_gunicorn port)" teatree.wsgi:application
    ;;
worker)
    worker_role
    ;;
slack-listener)
    require_git_guard
    require_metadata_refused
    python -P -m teatree.core.cleanup.venue_table_publisher &
    # The listener exits when no bot token is held, and each restart pays a Python start: wait here instead.
    until python -P -m teatree factory_secrets slack-bot-held; do
        echo "slack-listener: no Slack bot token stored; checking again in 300s"
        sleep 300
    done
    converge slack || echo "slack-listener: WARN the Slack wiring did not run (the reason is above)" >&2
    export_commit_identity
    exec t3 slack listen
    ;;
mcp)
    require_git_guard
    require_metadata_refused
    export_commit_identity
    exec t3 mcp serve --http 0.0.0.0:8765
    ;;
webhook-receiver)
    require_metadata_refused
    control="$(python -P -m teatree.deploy_roles gunicorn-control "$ROLE")"
    # It signs nothing, so it gets a key of its own per start; it stores each signed delivery and reacts to none.
    FACTORY_SECRET_KEY="$(head -c 32 /dev/urandom | od -An -tx1 | tr -d ' \n')" \
        exec python -P -m gunicorn --workers 1 --threads 4 "$control" --bind 0.0.0.0:8090 \
        teatree.webhook_receiver.wsgi:application
    ;;
*)
    echo "entrypoint: no arm for the role ${ROLE}" >&2
    exit 64
    ;;
esac
