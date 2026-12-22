#!/usr/bin/env bash
# The factory's figures on the status line. Sourced by statusline.sh, `_factory_segment` sets `_factory_line` from a
# per-user cache with builtins. The detached refresh calls the installed factory client and rewrites the cache.

_factory_here="${BASH_SOURCE[0]%/*}"
_factory_dir="${TMPDIR:-/tmp}/t3-factory-figures-$UID"
_factory_refresh_after=120
_factory_stale_after=600
_factory_lock_stale_after=60

_factory_number() {
    local pattern='^[0-9]+(\.[0-9]+)?$'
    [[ $1 =~ $pattern ]] && _factory_n="${1%.0}" || _factory_n="?"
}

_factory_age() {
    local seconds=$(($1 - $2))
    [ "$seconds" -lt 0 ] && seconds=0
    if [ "$seconds" -lt 60 ]; then _factory_age_text="${seconds}s"
    elif [ "$seconds" -lt 3600 ]; then _factory_age_text="$((seconds / 60))m"
    else _factory_age_text="$((seconds / 3600))h"
    fi
}

_factory_pair() {
    _factory_number "$1"; local used="$_factory_n"
    _factory_number "$2"
    if [ "$used" = "?" ] || [ "$_factory_n" = "?" ]; then _factory_pair_text="?"; else _factory_pair_text="$used/$_factory_n${3:-}"; fi
}

_factory_private_cache_dir() {
    local entry
    [ ! -L "$_factory_dir" ] && [ -d "$_factory_dir" ] && [ -O "$_factory_dir" ] || return 1
    entry=$(LC_ALL=C ls -ld "$_factory_dir" 2>/dev/null) || return 1
    case "$entry" in
        'drwx------ '*) return 0 ;;
        'drwx------@ '*)
            # The extended-attribute marker can appear even when an ACL is present.
            entry=$(LC_ALL=C ls -lde "$_factory_dir" 2>/dev/null) || return 1
            [[ $entry == 'drwx------@ '* && $entry != *$'\n'* ]] ;;
        *) return 1 ;;
    esac
}

_factory_segment() {
    local key value state="" fetched=0 now age_text busy="" total="" queued="" mem_used="" mem_total="" disk_used=""
    local disk_total="" load="" cores="" measured=""
    _factory_line=""
    _factory_url
    if [ -z "$_factory_url_value" ]; then _factory_line="${_LBL:-}factory ? no-url${_RST:-}"; return; fi
    if { [ -L "$_factory_dir" ] || [ -e "$_factory_dir" ]; } && ! _factory_private_cache_dir; then
        _factory_line="${_LBL:-}factory ? unsafe-cache${_RST:-}"
        return
    fi
    if [ ! -L "$_factory_dir/cache" ] && [ -f "$_factory_dir/cache" ] && [ -r "$_factory_dir/cache" ]; then
        while IFS== read -r key value; do
            case "$key" in
                fetched_at) fetched="$value" ;;
                state) state="$value" ;;
                seats_busy) busy="$value" ;;
                seats_total) total="$value" ;;
                queued) queued="$value" ;;
                memory_used_gib) mem_used="$value" ;;
                memory_total_gib) mem_total="$value" ;;
                disk_used_gib) disk_used="$value" ;;
                disk_total_gib) disk_total="$value" ;;
                load) load="$value" ;;
                cores) cores="$value" ;;
                measured_at) measured="$value" ;;
            esac
        done < "$_factory_dir/cache"
    fi
    now=$(date +%s)
    [[ $fetched =~ ^[0-9]+$ ]] || { fetched=0; state=""; }
    if [ $((now - fetched)) -ge "$_factory_refresh_after" ]; then
        ( set -m; bash "${BASH_SOURCE[0]}" refresh </dev/null >/dev/null 2>&1 & )
    fi
    if [ -z "$state" ]; then _factory_line="${_LBL:-}factory ? pending${_RST:-}"; return; fi
    if [ "$state" != ok ]; then _factory_line="${_LBL:-}factory ? ${state}${_RST:-}"; return; fi
    if [ $((now - fetched)) -ge "$_factory_stale_after" ]; then _factory_line="${_LBL:-}factory ? stale${_RST:-}"; return; fi
    _factory_number "$busy"; local seats_busy="$_factory_n"
    _factory_number "$total"; local seats="$seats_busy/$_factory_n"
    [ "$seats_busy" = "?" ] || [ "$_factory_n" = "?" ] && seats="?"
    _factory_number "$queued"; local queue="$_factory_n"
    _factory_pair "$mem_used" "$mem_total" G; local mem="$_factory_pair_text"
    _factory_pair "$disk_used" "$disk_total" G; local disk="$_factory_pair_text"
    _factory_pair "$load" "$cores"; local load_text="$_factory_pair_text"
    age_text="?"
    if [[ $measured =~ ^[0-9]+$ ]]; then _factory_age "$now" "$measured"; age_text="$_factory_age_text"; fi
    _factory_line="${_LBL:-}factory:${_RST:-} seats $seats${_LBL:-} · ${_RST:-}queue $queue${_LBL:-} · ${_RST:-}mem $mem"
    _factory_line="${_factory_line}${_LBL:-} · ${_RST:-}disk $disk${_LBL:-} · ${_RST:-}load $load_text${_LBL:-} · ${_RST:-}age $age_text"
}

_factory_url() {
    local settings="${CLAUDE_CONFIG_DIR:-$HOME/.claude}/settings.json" text pattern
    _factory_url_value=""
    if [ -r "$settings" ]; then
        text=$(<"$settings")
        pattern='"t3@[^"]*"[[:space:]]*:[[:space:]]*\{[^}]*"mcp_url"[[:space:]]*:[[:space:]]*"([^"]*)"'
        if [[ $text =~ $pattern ]]; then _factory_url_value="${BASH_REMATCH[1]}"; return; fi
    fi
    if [ -r "$_factory_here/../../.claude-plugin/plugin.json" ]; then
        text=$(<"$_factory_here/../../.claude-plugin/plugin.json")
        pattern='"mcp_url"[[:space:]]*:[[:space:]]*\{[^}]*"default"[[:space:]]*:[[:space:]]*"([^"]*)"'
        if [[ $text =~ $pattern ]]; then _factory_url_value="${BASH_REMATCH[1]}"; fi
    fi
}

_factory_reclaim_stale() {
    local lock="$1" held="$2" now="$3" guard="$_factory_dir/reclaim.$2"
    local claim="$guard/$$" previous pid rc=1
    if ! mkdir "$guard" 2>/dev/null; then
        [ ! -L "$guard" ] && [ -d "$guard" ] || return 1
        # A dead reclaimer cannot keep this generation locked. Remove only its own marker.
        for previous in "$guard/"*; do
            pid="${previous##*/}"
            [[ $pid =~ ^[1-9][0-9]*$ ]] && ! kill -0 "$pid" 2>/dev/null || continue
            rmdir "$previous" 2>/dev/null
        done
        rmdir "$guard" 2>/dev/null && mkdir "$guard" 2>/dev/null || return 1
    fi
    mkdir "$claim" 2>/dev/null || return 1
    # An empty guard may have been reclaimed before its marker was written.
    local marked=("$guard/"*)
    if [ "${#marked[@]}" -eq 1 ] && [ "${marked[0]}" = "$claim" ] &&
        [ "$(readlink "$lock" 2>/dev/null)" = "$held" ] &&
        rm -f "$lock" && ln -sn "$$:$now" "$lock" 2>/dev/null; then
        rc=0
    fi
    rmdir "$claim" "$guard" 2>/dev/null
    return "$rc"
}

_factory_lock() {
    local lock="$_factory_dir/refresh.lock" held since now owner stamp='^[1-9][0-9]*:[0-9]+$'
    now=$(date +%s)
    ln -sn "$$:$now" "$lock" 2>/dev/null && return 0
    held=$(readlink "$lock" 2>/dev/null) || return 1
    [[ $held =~ $stamp ]] || return 1
    owner="${held%%:*}"
    since="${held#*:}"
    [ $((now - since)) -ge "$_factory_lock_stale_after" ] && ! kill -0 "$owner" 2>/dev/null || return 1
    _factory_reclaim_stale "$lock" "$held" "$now"
}

_factory_unlock() {
    # A watchdog killed before it drops the inherited traps runs this too, with the refresh's own $$.
    [ "${BASHPID:-$$}" = "$$" ] || return 0
    local lock="$_factory_dir/refresh.lock" held
    held=$(readlink "$lock" 2>/dev/null)
    [ "${held%%:*}" = "$$" ] && rm -f "$lock"
    if [ -n "$_factory_refresh_tmp" ]; then
        rm -f "$_factory_refresh_tmp/cache"
        rmdir "$_factory_refresh_tmp"
    fi
}

_factory_write_cache() {
    local state="$1" sc="${2:-}" key pattern rows now
    now=$(date +%s)
    rows="fetched_at=$now"$'\n'"state=$state"
    for key in seats_busy seats_total queued memory_used_gib memory_total_gib disk_used_gib disk_total_gib load cores measured_at; do
        pattern="\"$key\":(null|[0-9.]+)"
        if [[ $sc =~ $pattern ]] && [ "${BASH_REMATCH[1]}" != null ]; then rows="$rows"$'\n'"$key=${BASH_REMATCH[1]}"; fi
    done
    [ ! -d "$_factory_dir/cache" ] || return 1
    printf '%s\n' "$rows" > "$_factory_refresh_tmp/cache" && mv -f "$_factory_refresh_tmp/cache" "$_factory_dir/cache"
}

_factory_refresh() {
    local budget="${FACTORY_FACTORY_REFRESH_BUDGET:-10}" url result python="${T3_HOOK_PYTHON:-python3}"
    _factory_refresh_tmp=""
    umask 077
    mkdir -p -m 700 "$_factory_dir" 2>/dev/null && _factory_private_cache_dir || return 0
    _factory_here=$(cd "$_factory_here" && pwd -P) || return 0
    cd "$_factory_dir" || return 0
    # Work relative to the opened directory so an ancestor rename cannot redirect cache writes.
    _factory_dir=.
    _factory_private_cache_dir || return 0
    _factory_lock || return 0
    trap _factory_unlock EXIT
    trap 'exit 143' TERM INT
    _factory_refresh_tmp=$(mktemp -d ./refresh.XXXXXXXX) || return 0
    _factory_url
    url="$_factory_url_value"
    [ -n "$url" ] || return 0
    if ! command -v "$python" >/dev/null 2>&1; then _factory_write_cache no-helper; return 0; fi
    result=$("$python" "$_factory_here/../../scripts/hooks/factory_mcp_client.py" factory_figures "$url" "$budget") ||
        result=unreachable
    _factory_write_cache "${result%%$'\n'*}" "${result#*$'\n'}"
}

if [ "${BASH_SOURCE[0]}" = "$0" ]; then
    case "${1:-}" in
        refresh) _factory_refresh ;;
    esac
fi
