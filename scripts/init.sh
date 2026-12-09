#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")/.."

if [ ! -f .env ]; then
  sed -e "s/^HERMES_UID=.*/HERMES_UID=$(id -u)/" \
      -e "s/^HERMES_GID=.*/HERMES_GID=$(id -g)/" \
      .env.example > .env
  echo "created .env (fill in API keys)"
fi

mkdir -p data/hermes/skills meetings
if [ ! -f data/hermes/config.yaml ]; then
  cp config/hermes-config.yaml data/hermes/config.yaml
  echo "seeded data/hermes/config.yaml"
fi
for skill in skills/*/; do
  name="$(basename "$skill")"
  if [ ! -d "data/hermes/skills/$name" ]; then
    cp -R "$skill" "data/hermes/skills/$name"
    echo "seeded skill $name"
  fi
done
