#!/usr/bin/env bash
# A run pod's forge CLI (agent-bin/glab, agent-bin/gh): it holds no forge login, so it names what serves each need.
cli="$1"
printf '%s has no forge login in a run pod. Use instead:\n' "$cli" >&2
while IFS=$'\t' read -r row_cli operation replacement; do
    [[ -z "$row_cli" || "$row_cli" == \#* || "$row_cli" != "$cli" ]] && continue
    printf '  %-30s %s\n' "$operation" "$replacement" >&2
done <"$(dirname "$0")/forge-routes"
exit 1
