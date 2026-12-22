#!/usr/bin/env bash
# Turns the t3 status line on for this machine; bash 3.2 and POSIX tools only, because a colleague's laptop has nothing else.
#   statusline_setup.sh [session-id]  opt the session in and add the status line to settings.json; exits 0 on every path
#   statusline_setup.sh --check       exit 0 when a status line is set up, 1 when none is, 2 when it cannot work

settings="${CLAUDE_CONFIG_DIR:-$HOME/.claude}/settings.json"
state_dir="${FACTORY_CLAUDE_STATUSLINE_STATE_DIR:-/tmp/claude-statusline}"
say() { printf 't3 status line: %s\n' "$1"; }

# The status line command is stored once and finds the plugin root again on every render, so an update (a new version
# directory) and a marketplace rename (a new `t3@...` key) need no new setup.
ROOT_LOOKUP='f=${CLAUDE_CODE_PLUGIN_CACHE_DIR:-${CLAUDE_CONFIG_DIR:-$HOME/.claude}/plugins}/installed_plugins.json; r=$(tr -d "\n" 2>/dev/null < "$f" | sed -n '"'"'s/.*"t3@[^"]*" *: *\[[^]]*"installPath" *: *"\([^"]*\)".*/\1/p'"'"')'
RESOLVER="$ROOT_LOOKUP"'; [ -n "$r" ] && [ -f "$r/hooks/scripts/statusline.sh" ] && exec bash "$r/hooks/scripts/statusline.sh" || echo t3 plugin not installed'

write_marker() {
    local marker="$state_dir/$1.teatree-active"
    local safe='^[A-Za-z0-9._-]+$'
    [[ $1 =~ $safe ]] || return 0
    if [ ! -d "$state_dir" ]; then
        mkdir -p "$state_dir" 2>/dev/null && chmod 1777 "$state_dir" 2>/dev/null
    fi
    : > "$marker" 2>/dev/null || say "cannot write $state_dir, so this session is not opted in; make it writable and load /t3:interactive again"
}

resolve_link() {
    local path="$1" hops=0 target
    while [ -L "$path" ] && [ "$hops" -lt 40 ]; do
        target=$(readlink "$path") || break
        case "$target" in /*) path="$target" ;; *) path="${path%/*}/$target" ;; esac
        hops=$((hops + 1))
    done
    printf '%s\n' "$path"
}

write_settings() {
    local content="$1" real temp
    real=$(resolve_link "$settings")
    temp="$real.t3-new.$$"
    mkdir -p "${real%/*}" 2>/dev/null
    if [ -f "$real" ]; then cp -p "$real" "$temp" 2>/dev/null; fi
    if printf '%s\n' "$content" > "$temp" 2>/dev/null && mv "$temp" "$real" 2>/dev/null; then return 0; fi
    rm -f "$temp" 2>/dev/null
    say "cannot write $settings; the status line was not added"
    return 1
}

status_line_command() {
    local pattern='"statusLine"[[:space:]]*:[[:space:]]*\{[^}]*"command"[[:space:]]*:[[:space:]]*"(([^"\\]|\\.)*)"'
    _command=""
    if [[ $1 =~ $pattern ]]; then _command="${BASH_REMATCH[1]}"; fi
}

has_status_line() {
    local pattern='"statusLine"[[:space:]]*:'
    [[ $1 =~ $pattern ]]
}

is_object() {
    local opening='^[[:space:]]*\{' closing='\}[[:space:]]*$'
    [[ $1 =~ $opening ]] && [[ $1 =~ $closing ]]
}

is_ours() {
    local removed_installer='^([^[:space:]]*/hooks/scripts/statusline\.sh)([[:space:]]|$)'
    _removed_installer_script=""
    if [[ $1 =~ $removed_installer ]]; then
        _removed_installer_script="${BASH_REMATCH[1]}"
        case "$_removed_installer_script" in "~/"*) _removed_installer_script="$HOME/${_removed_installer_script#"~/"}" ;; esac
        return 0
    fi
    [[ $1 == *installed_plugins.json*statusline.sh* ]]
}

removed_installer_script_cannot_run() {
    case "$_removed_installer_script" in /*) [ ! -x "$_removed_installer_script" ] ;; *) true ;; esac
}

say_removed_installer_script_cannot_run() {
    say "set, but $_removed_installer_script is not an absolute path to an executable file; delete that statusLine entry from $settings"
}

install() {
    local body="" empty='^[[:space:]]*$' bare='^[[:space:]]*\{[[:space:]]*\}[[:space:]]*$' escaped block rest
    escaped=$(printf '%s' "$RESOLVER" | sed -e 's/\\/\\\\/g' -e 's/"/\\"/g')
    block="{\"type\": \"command\", \"command\": \"$escaped\", \"refreshInterval\": 60}"
    if [ -f "$settings" ]; then body=$(<"$settings"); fi
    if [[ $body =~ $empty ]]; then
        write_settings "{"$'\n'"  \"statusLine\": $block"$'\n'"}" && say "installed in $settings"
        return
    fi
    if ! is_object "$body"; then
        say "left $settings alone because it is not a JSON object"
        return
    fi
    if has_status_line "$body"; then
        status_line_command "$body"
        if ! is_ours "$_command"; then say "kept your own status line${_command:+: $_command}"; return; fi
        if [ -n "$_removed_installer_script" ] && removed_installer_script_cannot_run; then
            say_removed_installer_script_cannot_run
        else
            say "ready"
        fi
        return
    fi
    if [[ $body =~ $bare ]]; then
        write_settings "{"$'\n'"  \"statusLine\": $block"$'\n'"}" && say "installed in $settings"
        return
    fi
    rest="${body#*\{}"
    write_settings "{"$'\n'"  \"statusLine\": $block,$rest" && say "installed in $settings"
}

check() {
    local body f r
    if [ ! -f "$settings" ]; then say "no status line set ($settings is absent)"; return 1; fi
    body=$(<"$settings")
    if ! is_object "$body"; then say "$settings is not valid JSON"; return 2; fi
    if ! has_status_line "$body"; then say "no status line set in $settings"; return 1; fi
    status_line_command "$body"
    if ! is_ours "$_command"; then say "your own status line is set${_command:+: $_command}"; return 0; fi
    if [ -n "$_removed_installer_script" ]; then
        if removed_installer_script_cannot_run; then say_removed_installer_script_cannot_run; return 2; fi
        say "ready ($_removed_installer_script)"
        return 0
    fi
    eval "$ROOT_LOOKUP"
    if [ -n "$r" ] && [ -f "$r/hooks/scripts/statusline.sh" ]; then say "ready (plugin root $r)"; return 0; fi
    say "set, but the t3 plugin is not installed (no t3 entry in ${CLAUDE_CODE_PLUGIN_CACHE_DIR:-${CLAUDE_CONFIG_DIR:-$HOME/.claude}/plugins}/installed_plugins.json)"
    return 2
}

if [ "${1:-}" = "--check" ]; then
    check
    exit $?
fi
[ -n "${1:-}" ] && write_marker "$1"
install
exit 0
