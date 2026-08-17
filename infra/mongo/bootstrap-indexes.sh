#!/usr/bin/env bash
set -Eeuo pipefail

readonly mongo_uri="${MONGO_REPLICA_URI:-mongodb://mongo:27017/admin?replicaSet=rs0&directConnection=true}"
readonly bootstrap_script="/opt/mas-mongo/bootstrap-indexes.js"

for ((attempt = 1; attempt <= 60; attempt += 1)); do
  if mongosh --quiet "${mongo_uri}" \
      --eval 'const h = db.adminCommand({ hello: 1 }); quit(h.ok === 1 && h.isWritablePrimary === true ? 0 : 1)' \
      >/dev/null 2>&1; then
    exec mongosh --quiet "${mongo_uri}" --file "${bootstrap_script}"
  fi

  sleep 2
done

echo "MongoDB replica set did not become writable within 120 seconds." >&2
exit 1
