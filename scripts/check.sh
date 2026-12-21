#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."

for file in scripts/*.sh tests/*.sh; do bash -n "$file"; done
docker compose --env-file .env.example --profile dashboard --profile mail-sync config --no-env-resolution --quiet
if git ls-files | grep -E '(^|/)(__pycache__|node_modules|data|meetings)/|\.pyc$|(^|/)\.env$'; then
  echo "Refusing tracked local state, credentials or build artifacts" >&2
  exit 1
fi

# No Compose services, production bind mounts, inherited secrets or external network.
image=$(docker build --quiet --target checks .)
docker run --rm --network none --add-host opencode.ai:127.0.0.1 \
  --tmpfs /opt/data:exec "$image"
