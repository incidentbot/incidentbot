#!/bin/sh
# Try the upgrade to v3 on a copy of a v2 database, and throw the copy away.
#
#   pg_dump -Fc -h <host> -U <user> <database> > incidentbot-v2.dump
#   scripts/rehearse_upgrade.sh incidentbot-v2.dump
#
# Only the dump is read. If it comes from a newer Postgres than 17, set POSTGRES_TAG.
set -eu

[ $# -eq 1 ] && [ -r "$1" ] || {
    echo "usage: $0 <file made with pg_dump -Fc>" >&2
    exit 2
}

compose() { docker compose --progress quiet -f "$(dirname "$0")/rehearse-upgrade.yml" "$@"; }
trap 'compose down --volumes >/dev/null 2>&1' EXIT
trap 'exit 1' HUP INT TERM

compose down --volumes >/dev/null 2>&1 # what an interrupted run may have left
compose build --quiet v3
compose up --detach --wait --quiet-pull db
echo "Restoring the copy..."
compose exec -T db pg_restore --exit-on-error --no-owner --no-privileges \
    -U incident_bot -d incident_bot <"$1"
compose run --rm --no-deps -T v3
