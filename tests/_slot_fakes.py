"""Stand-ins for `uv` and `psql` that let a slot test run be observed without Postgres.

A directory is the cluster: `$FAKE_CLUSTER/<name>` is a database and holds its comment; `<name>.flushed` and
`<name>.unmigrated` mark a database a flushing test emptied or one built without migrations; `<name>.busy` makes
dropping it fail; `$FAKE_WINNER` names a database another run creates just before this run's CREATE DATABASE for it.
`$FAKE_CALLS` records every psql statement and
every uv run, in order, and `$MIGRATE_LOG` holds the last `migrate` run's arguments, directory, database URL, tenant
and Django secret key. A psql given no statement is a session: it logs `session <$PGAPPNAME> on <database>`, holds
`<$PGAPPNAME>.session` (its pid) while it lives, answers a lock query (never, with `$SESSION_SILENT`),
and outlives the end of its input with `$SESSION_LINGERS`. A session asking for an advisory lock holds
`<key>.advisory` under flock until it ends, so a second session asking for the same key waits. The session query
lists the live ones. `$RESTORE_HANGS` makes
`pg_restore` wait until it is killed, and `$MIGRATE_RELEASE` makes a migrate wait for that file. `dslr` keeps a snapshot
`<name>` of the database its `DATABASE_URL` names as `dslr_<timestamp>_<name>` and restores one by copying it over
that database, which must exist, as dslr drops it first. Dropping a database a `.busy` marker names fails, unless the drop forces it.
With `$DSLR_CHECK_LOGIN` it logs in as dslr 0.6 does: with the password `urlparse` reads from `DATABASE_URL`, as it
stands, and never with `PGPASSWORD`. Every stand-in names itself in `$POD_ENV_SEEN` when the pod's own Django settings
or database password reach it.
"""

SEES_POD_ENV = r"""pod_env="${DJANGO_SETTINGS_MODULE-}${POSTGRES_PASSWORD-}"
[ -z "$pod_env" ] || echo "${0##*/}" >> "${POD_ENV_SEEN:-/dev/null}"
"""

FAKE_UV = (
    r"""#!/bin/sh
"""
    + SEES_POD_ENV
    + r"""case " $* " in *" --help "*) printf '%s\n' '  --reuse-db' '  --create-db'; exit 0 ;; esac
printf '%s\n' "$*" > "$UV_LOG"
pwd >> "$UV_LOG"
printf '%s\n' "$DATABASE_URL" "$WT_VARIANT" "$REDIS_URL" "${SHOP_QUEUE-unset}" >> "$UV_LOG"
if [ -n "${FAKE_CLUSTER:-}" ]; then
  printf 'uv %s\n' "$*" >> "$FAKE_CALLS"
  case " $* " in
    *" migrate "*)
      printf '%s\n' "$*" "$(pwd)" "$DATABASE_URL" "$WT_VARIANT" "${DJANGO_SECRET_KEY-unset}" > "$MIGRATE_LOG"
      [ -z "${MIGRATE_RELEASE:-}" ] || while [ ! -e "$MIGRATE_RELEASE" ]; do sleep 0.02; done
      [ -z "${UV_MIGRATE_EXIT:-}" ] || exit "$UV_MIGRATE_EXIT"
      exit 0 ;;
  esac
  built="test_${DATABASE_URL##*/}"
  case " $* " in
    *" --create-db "*) /bin/rm -f "$FAKE_CLUSTER/$built" "$FAKE_CLUSTER/$built.flushed" ;;
  esac
  [ -e "$FAKE_CLUSTER/$built" ] || : > "$FAKE_CLUSTER/$built"
  [ -z "${UV_FLUSHES:-}" ] || : > "$FAKE_CLUSTER/$built.flushed"
fi
exit "${UV_EXIT:-0}"
"""
)

FAKE_PSQL = (
    r"""#!/bin/sh
"""
    + SEES_POD_ENV
    + r"""logged="$*"
database=""
sql=""
while [ $# -gt 0 ]; do
  case "$1" in
    -d) database=$2; shift ;;
    -Atc) sql=$2; shift ;;
  esac
  shift
done
if [ ! -e "$PSQL_LOG" ]; then
  printf '%s\n' "$logged" "$PGCONNECT_TIMEOUT" > "$PSQL_LOG"
  if [ "$PGPASSWORD" = "$PSQL_EXPECTED_PASSWORD" ]; then echo 'password matches' >> "$PSQL_LOG"; fi
  env | sed -n 's/^\(PG[^=]*\)=.*/\1/p' >> "$PSQL_LOG"
fi
if [ -n "${PSQL_EXIT:-}" ]; then
  printf '%s\n' "${PSQL_ERROR:-}" >&2
  exit "$PSQL_EXIT"
fi
[ -n "${FAKE_CLUSTER:-}" ] || exit 0
if [ -z "$sql" ]; then
  session="$FAKE_CLUSTER/${PGAPPNAME:-psql}.session"
  printf '%s' "$$" > "$session"
  trap 'rm -f "$session"' EXIT
  trap 'exit 143' TERM
  printf 'session %s on %s\n' "${PGAPPNAME:-}" "$database" >> "$FAKE_CALLS"
  while IFS= read -r line; do
    case "$line" in
      "SELECT 1;") echo 1 ;;
      "DROP DATABASE IF EXISTS "*)
        if "$0" -d "$database" -Atc "${line%;}"; then echo false; else echo true; fi ;;
      *"pg_try_advisory_lock(hashtext('"*)
        key=${line#*hashtext(\'}
        key=${key%%\'*}
        [ -z "${SESSION_SILENT:-}" ] || continue
        exec 8>"$FAKE_CLUSTER/$key.advisory"
        if flock -n 8; then
          printf 'lock %s\n' "$key" >> "$FAKE_CALLS"
          echo t
        else
          echo f
        fi ;;
    esac
  done
  [ -z "${SESSION_LINGERS:-}" ] || exec sleep 600
  exit 0
fi
printf 'psql %s %s\n' "$database" "$sql" >> "$FAKE_CALLS"
case "$sql" in
  "SELECT datname"*)
    for entry in "$FAKE_CLUSTER"/*; do
      name=${entry##*/}
      case "$name" in *.flushed|*.unmigrated|*.busy|*.session|*.advisory|"*") continue ;; esac
      printf '%s\t%s\n' "$name" "$(cat "$entry")"
    done ;;
  "SELECT application_name"*)
    for entry in "$FAKE_CLUSTER"/*.session; do
      [ -e "$entry" ] || continue
      if kill -0 "$(cat "$entry")" 2>/dev/null; then name=${entry##*/}; echo "${name%.session}"; fi
    done ;;
  "CREATE DATABASE "*)
    name=${sql#CREATE DATABASE \"}
    name=${name%%\"*}
    [ "${PSQL_CREATE_FAIL:-}" != "$name" ] || exit 1
    template=""
    case "$sql" in *" TEMPLATE \""*) template=${sql#* TEMPLATE \"}; template=${template%\"} ;; esac
    [ "${FAKE_WINNER:-}" != "$name" ] || printf winner > "$FAKE_CLUSTER/$name"
    if [ -e "$FAKE_CLUSTER/$name" ]; then
      echo "ERROR:  database \"$name\" already exists" >&2
      exit 1
    fi
    if [ -n "$template" ]; then
      if [ ! -e "$FAKE_CLUSTER/$template" ] || [ -e "$FAKE_CLUSTER/$template.busy" ]; then
        echo "ERROR:  source database \"$template\" is being accessed by other users" >&2
        exit 1
      fi
      : > "$FAKE_CLUSTER/$name"
    else
      : > "$FAKE_CLUSTER/$name"
    fi ;;
  "ALTER DATABASE "*)
    old=${sql#ALTER DATABASE \"}
    old=${old%%\"*}
    new=${sql#* RENAME TO \"}
    new=${new%\"}
    mv "$FAKE_CLUSTER/$old" "$FAKE_CLUSTER/$new"
;;
  "SELECT to_regclass"*)
    if [ -e "$FAKE_CLUSTER/$database.unmigrated" ]; then echo f; else echo t; fi ;;
  "SELECT (SELECT count"*)
    if [ -e "$FAKE_CLUSTER/$database.flushed" ]; then echo t; else echo f; fi ;;
  "DROP DATABASE IF EXISTS "*)
    name=${sql#DROP DATABASE IF EXISTS \"}
    name=${name%%\"*}
    if [ -e "$FAKE_CLUSTER/$name.busy" ] && [ "${sql%WITH (FORCE)}" = "$sql" ]; then
      echo "ERROR:  database \"$name\" is being accessed by other users" >&2
      exit 1
    fi
    rm -f "$FAKE_CLUSTER/$name" "$FAKE_CLUSTER/$name.flushed" "$FAKE_CLUSTER/$name.unmigrated" ;;
  "COMMENT ON DATABASE "*)
    name=${sql#COMMENT ON DATABASE \"}
    name=${name%%\"*}
    value=${sql#*IS \'}
    printf '%s' "${value%\'}" > "$FAKE_CLUSTER/$name" ;;
esac
exit 0
"""
)

FAKE_DROPDB = (
    r"""#!/bin/sh
"""
    + SEES_POD_ENV
    + r"""name=""
while [ $# -gt 0 ]; do
  case "$1" in
    -h|-U|-p) shift ;;
    -*) ;;
    *) name=$1 ;;
  esac
  shift
done
[ -z "${FAKE_CLUSTER:-}" ] || printf 'dropdb %s\n' "$name" >> "$FAKE_CALLS"
rm -f "$FAKE_CLUSTER/$name" "$FAKE_CLUSTER/$name.flushed" "$FAKE_CLUSTER/$name.unmigrated"
exit 0
"""
)

FAKE_PG_RESTORE = (
    r"""#!/bin/sh
"""
    + SEES_POD_ENV
    + r"""# Records the restore's arguments, directory and password, fails with $RESTORE_EXIT when asked to, or hangs.
[ -z "${FAKE_CLUSTER:-}" ] || printf 'pg_restore %s\n' "$*" >> "$FAKE_CALLS"
printf '%s\n' "$*" "$(pwd)" "${PGPASSWORD-unset}" > "$RESTORE_LOG"
[ -z "${RESTORE_HANGS:-}" ] || exec sleep 600
exit "${RESTORE_EXIT:-0}"
"""
)

FAKE_CREATEDB = (
    r"""#!/bin/sh
"""
    + SEES_POD_ENV
    + r"""name=""
while [ $# -gt 0 ]; do
  case "$1" in
    -h|-U|-p|-T) shift ;;
    -*) ;;
    *) name=$1 ;;
  esac
  shift
done
[ -z "${FAKE_CLUSTER:-}" ] || printf 'createdb %s\n' "$name" >> "$FAKE_CALLS"
: > "$FAKE_CLUSTER/$name"
"""
)

FAKE_DSLR = (
    r"""#!/bin/sh
"""
    + SEES_POD_ENV
    + r"""database=${DATABASE_URL##*/}
printf 'dslr %s on %s\n' "$*" "$database" >> "$FAKE_CALLS"
if [ -n "${DSLR_CHECK_LOGIN:-}" ]; then
  netloc=${DATABASE_URL#*://}
  netloc=${netloc%%[/?#]*}
  given=""
  case "$netloc" in *:*@*) userinfo=${netloc%@*}; given=${userinfo#*:} ;; esac
  [ "$given" = "$PSQL_EXPECTED_PASSWORD" ] || { echo 'fe_sendauth: no password supplied' >&2; exit 1; }
fi
case "$1" in
  list)
    [ -z "${DSLR_LIST_EXIT:-}" ] || exit "$DSLR_LIST_EXIT"
    for entry in "$FAKE_CLUSTER"/dslr_*; do
      [ -e "$entry" ] || continue
      name=${entry##*/}
      name=${name#dslr_}
      printf '%s\n' "${name#*_}"
    done ;;
  snapshot)
    if [ "$2" = "-y" ]; then name=$3; else name=$2; fi
    [ -z "${DSLR_SNAPSHOT_EXIT:-}" ] || exit "$DSLR_SNAPSHOT_EXIT"
    [ -e "$FAKE_CLUSTER/$database" ] || exit 1
    if [ "$2" = "-y" ]; then rm -f "$FAKE_CLUSTER"/dslr_*_"$name"; fi
    cp "$FAKE_CLUSTER/$database" "$FAKE_CLUSTER/dslr_$(date +%s)_$name" ;;
  restore)
    [ -z "${DSLR_RESTORE_RELEASE:-}" ] || while [ ! -e "$DSLR_RESTORE_RELEASE" ]; do sleep 0.02; done
    [ -e "$FAKE_CLUSTER/$database" ] || { echo "database \"$database\" does not exist" >&2; exit 1; }
    for entry in "$FAKE_CLUSTER"/dslr_*_"$2"; do
      [ -e "$entry" ] || { echo "Snapshot with name \"$2\" does not exist." >&2; exit 1; }
      [ -z "${DSLR_RESTORE_EXIT:-}" ] || { echo "${DSLR_RESTORE_ERROR:-restore failed}" >&2; exit "$DSLR_RESTORE_EXIT"; }
      [ "$(cat "$entry")" != damaged ] || { echo "invalid snapshot" >&2; exit 1; }
      cp "$entry" "$FAKE_CLUSTER/$database"
      exit 0
    done ;;
  delete)
    rm -f "$FAKE_CLUSTER"/dslr_*_"$2" ;;
esac
"""
)
