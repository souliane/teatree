#!/usr/bin/env bash
# Install the client of the test server's major on a GitHub-hosted machine and put it first on the job's PATH.
#
#   scripts/ci/install-postgres-client.sh
set -euo pipefail

major="$(PYTHONPATH=src python3 -c 'from teatree.deploy_layout import DATABASE_MAJOR; print(DATABASE_MAJOR)')"
sudo apt-get update -qq
sudo apt-get install -y -qq postgresql-common >/dev/null
sudo /usr/share/postgresql-common/pgdg/apt.postgresql.org.sh -y >/dev/null
sudo apt-get install -y -qq "postgresql-client-${major}" >/dev/null
bin="/usr/lib/postgresql/${major}/bin"
"$bin/psql" --version
"$bin/pg_dump" --version
printf '%s\n' "$bin" >>"${GITHUB_PATH:?set by the runner}"
