#!/usr/bin/env bash
set -Eeuo pipefail

readonly mongo_uri="${MONGO_DIRECT_URI:-mongodb://mongo:27017/admin?directConnection=true}"
readonly init_script="/opt/mas-mongo/init-replica-set.js"

for ((attempt = 1; attempt <= 60; attempt += 1)); do
  if mongosh --quiet "${mongo_uri}" \
      --eval 'const p = db.adminCommand({ ping: 1 }); quit(p.ok === 1 ? 0 : 1)' \
      >/dev/null 2>&1; then
    exec mongosh --quiet "${mongo_uri}" --file "${init_script}"
  fi

  sleep 2
done

echo "MongoDB did not accept connections within 120 seconds." >&2
exit 1
