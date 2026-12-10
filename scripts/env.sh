#!/usr/bin/env bash
# Writes .env from Infisical plus host-local HERMES_UID/HERMES_GID.
# Run from anywhere; writes to the repo root of the current checkout (works in worktrees).
set -euo pipefail

cd "$(dirname "$0")/.."

PROJECT_ID="c0ce7704-01aa-4f74-999f-b34b9ae81d8e"
ENVIRONMENT="${INFISICAL_ENV:-dev}"

infisical secrets-manager secrets export \
  --projectId "$PROJECT_ID" \
  --env "$ENVIRONMENT" \
  --format dotenv \
  --output-file .env

printf 'HERMES_UID=%s\nHERMES_GID=%s\n' "$(id -u)" "$(id -g)" >> .env
chmod 600 .env

echo "wrote .env from infisical ($ENVIRONMENT)"
