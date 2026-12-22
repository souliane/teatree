#!/usr/bin/env bash
# Writes the control database's password and the URL the roles read into DIR when absent, both mode 0600:
# DIR/password (the key of the Secret factory-postgres) and DIR/factory-control-db-url (a key of factory-secrets).
# A second run changes nothing; it never prints either value and no value reaches a command line.
#
#   database-credentials.sh DIR
set -euo pipefail

[ $# -eq 1 ] || {
    echo "usage: database-credentials.sh DIR" >&2
    exit 64
}
dir="$1"
password="$dir/password"
url="$dir/factory-control-db-url"
umask 077
install -d -m 0700 "$dir"

if [ ! -s "$password" ]; then
    [ ! -s "$url" ] || {
        echo "database-credentials: ${url} names a password ${password} no longer holds; restore it or remove both" >&2
        exit 65
    }
    # 32 random bytes as hex: nothing a URL would have to escape.
    od -An -tx1 -N32 /dev/urandom | tr -d ' \n' >"$password.new"
    mv -f "$password.new" "$password"
fi
if [ ! -s "$url" ]; then
    # The Service, user and database of postgres.yaml beside this script.
    { printf 'postgresql://teatree:' && cat "$password" && printf '@postgres:5432/teatree'; } >"$url.new"
    mv -f "$url.new" "$url"
fi
