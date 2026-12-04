#!/bin/sh
# Datenverzeichnis (z. B. Cloud-Volume) dem unprivilegierten Benutzer übergeben, dann Rechte abgeben.
set -e
DATA_DIR="$(dirname "${MAILHUB_DB:-/app/data/mailhub.sqlite3}")"
mkdir -p "$DATA_DIR"
if [ "$(id -u)" = "0" ]; then
  chown -R mailhub:mailhub "$DATA_DIR"
  exec setpriv --reuid=mailhub --regid=mailhub --init-groups "$@"
fi
exec "$@"
