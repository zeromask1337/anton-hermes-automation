#!/usr/bin/env bash
set -euo pipefail
cd /checks
if [[ -e .env || -e data || -e meetings || -e /opt/data/config.yaml ]]; then
  echo "Expected a clean build context and a disposable Hermes home" >&2
  exit 1
fi
npm run typecheck
python3 tests/onboarding.py
python3 tests/agent_onboarding.py
bash scripts/init.sh
diff -r skills data/hermes/skills
cmp config/hermes-config.yaml data/hermes/config.yaml
cmp config/himalaya/config.example.toml data/hermes/.config/himalaya/config.toml
cp -R data/hermes/. /opt/data/
cp -R plugins /opt/data/

# Reinitialization must preserve the operator's configuration and skill edits.
seeded=(.env data/hermes/{config.yaml,.config/himalaya/config.toml,skills/himalaya-gmail/SKILL.md,skills/himalaya-gmail/scripts/receipts.py})
for file in "${seeded[@]}"; do
  echo "# local edit" >> "$file"
done
bash scripts/init.sh
for file in "${seeded[@]}"; do
  grep -qx '# local edit' "$file"
done
echo "Bootstrap and reinitialization passed"

# Loopback servers get a disposable certificate valid only inside this container.
openssl req -x509 -newkey rsa:2048 -nodes -days 1 -subj '/CN=localhost' \
  -addext 'subjectAltName=DNS:opencode.ai,IP:127.0.0.1' \
  -keyout /tmp/fixture.key -out /tmp/fixture.crt 2>/dev/null
export SSL_CERT_FILE=/tmp/fixture.crt NODE_EXTRA_CA_CERTS=/tmp/fixture.crt
node --test tests/*.mts
timeout 120 python3 -u tests/workflows.py
