#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."

if command -v pyright >/dev/null; then
  pyright
elif command -v mypy >/dev/null; then
  mypy --explicit-package-bases --check-untyped-defs --ignore-missing-imports plugins/jev-router
else
  echo "Skipping Python typecheck: install pyright or mypy"
fi
python3 -m py_compile plugins/jev-router/*.py
git ls-files -z --cached --others --exclude-standard -- '*.js' '*.mjs' |
  while IFS= read -r -d '' file; do node --check "$file"; done
if command -v tsc >/dev/null && node -p 'require.resolve("@types/node/package.json")' >/dev/null 2>&1; then
  tsc --noEmit --allowJs --checkJs --target es2022 --module nodenext scripts/*.mjs
else
  echo "Skipping JS typecheck: requires tsc and @types/node"
fi
for file in scripts/*.sh; do bash -n "$file"; done
docker compose --profile dashboard config -q
if git ls-files | grep -E '(^|/)__pycache__/|\.pyc$'; then
  echo "Tracked Python cache files" >&2
  exit 1
fi
echo "Syntax, Compose and tracked files OK"
python3 -m unittest discover -s tests -v
