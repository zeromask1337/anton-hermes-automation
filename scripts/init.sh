#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")/.."

if [ ! -f .env ]; then
  sed -e "s/^HERMES_UID=.*/HERMES_UID=$(id -u)/" \
      -e "s/^HERMES_GID=.*/HERMES_GID=$(id -g)/" \
      .env.example > .env
  echo "created .env (fill in API keys)"
fi

mkdir -p data/hermes meetings
if [ ! -f data/hermes/config.yaml ]; then
  cp config/hermes-config.yaml data/hermes/config.yaml
  echo "seeded data/hermes/config.yaml"
fi
