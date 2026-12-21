#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")/.."

if [ ! -f .env ]; then
  sed -e "s/^HERMES_UID=.*/HERMES_UID=$(id -u)/" \
      -e "s/^HERMES_GID=.*/HERMES_GID=$(id -g)/" \
      .env.example > .env
  echo "created .env (fill in API keys)"
fi

mkdir -p data/hermes/skills data/hermes/.config/himalaya meetings
mkdir -p -m 700 data/hermes/mail-archive
if [ ! -f data/hermes/config.yaml ]; then
  cp config/hermes-config.yaml data/hermes/config.yaml
  echo "seeded data/hermes/config.yaml"
fi
if [ ! -f data/hermes/.config/himalaya/config.toml ]; then
  cp config/himalaya/config.example.toml data/hermes/.config/himalaya/config.toml
  echo "seeded data/hermes/.config/himalaya/config.toml (edit the account)"
fi
for skill in skills/*/; do
  name="$(basename "$skill")"
  if [ ! -d "data/hermes/skills/$name" ]; then
    cp -R "$skill" "data/hermes/skills/$name"
    echo "seeded skill $name"
  fi
done
