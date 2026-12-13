<img src="assets/icon.svg" width="64" height="64" alt="">

# anton-hermes-automation

Dockerized [Hermes Agent](https://github.com/NousResearch/hermes-agent) for the Bitrix24 / Telegram / meetings automation project. Created in [T3 Code](https://t3.codes).

## Quick start

Telegram DMs and groups require `TELEGRAM_ALLOWED_USERS` (comma-separated numeric user IDs). Existing installs: set both Telegram policies to `allowlist` in `data/hermes/config.yaml` and remove any `GATEWAY_ALLOW_ALL_USERS=true` override.

```sh
./scripts/init.sh                     # creates .env (uid/gid of you) and data/hermes/config.yaml
$EDITOR .env                          # OPENCODE_GO_API_KEY, TELEGRAM_BOT_TOKEN, TELEGRAM_ALLOWED_USERS, GMAIL_APP_PASSWORD
$EDITOR data/hermes/.config/himalaya/config.toml   # set your Gmail address (seeded from config/himalaya/config.example.toml)
docker compose up -d --build gateway  # Telegram gateway (long polling, no inbound ports); builds the image with himalaya
docker compose logs -f gateway
```

Model: `claude-haiku-5-5` via OpenCode Go (`agent.reasoning_overrides: "none"`), set in `config/hermes-config.yaml` (seeded to `data/hermes/config.yaml`). Change it with `docker compose exec gateway hermes model`.

Jev routing (`plugins/jev-router`, uses `OPENCODE_GO_API_KEY` with `jev-1.14` on OpenCode Go): Jev sees every message before the LLM and picks a route (Bitrix read, source search, task draft, digest, or plain chat). It also checks for prompt injection and handles draft approve/reject/edit by chat reply. Bitrix writes, deletes and `himalaya ... send` need approval: an approved draft runs without a second prompt, otherwise Hermes asks. Creates need a read of the same entity first. Audit log: `data/hermes/jev/audit.jsonl`. If Jev is down, the message runs as plain chat and writes still need approval.

Bitrix24 (mcp-b24 over stdio): two auth modes, set in `.env`, then `docker compose up -d --build gateway`.

- OAuth app (used here): Developer resources → Other → Local application, full scopes, handler and install paths on any URL that returns 200. Open the app once from the portal, copy `AUTH_ID`/`REFRESH_ID` from the request into `BX24_ACCESS_TOKEN`/`BX24_REFRESH_TOKEN`, and set `BX24_CLIENT_ID`, `BX24_CLIENT_SECRET`, `BX24_DOMAIN`, `BX24_OAUTH_SERVER=https://<portal>`, `BX24_MODE=oauth`. `event.*` and `crm.automation.trigger.list` need this mode.
- Webhook fallback: `BX24_MODE=webhook` plus `BX24_WEBHOOK_URL`.

`BX24_TOKEN_FILE` defaults to `/opt/data/bitrix24-token.json` (`data/hermes/bitrix24-token.json` on the host). Remove any empty `BX24_TOKEN_FILE=` entry from an existing `.env` so rotated tokens persist across restarts. `init.sh` seeds `data/hermes/config.yaml` only when missing; merge template changes into existing configs before rebuilding. Check from the container: `docker compose exec gateway mcp-b24` (it waits on stdin; Ctrl-C to exit). From Telegram, ask the agent to run `bx24_health`.

Webapp (browser workspace, loopback only on port 9120):

```sh
docker compose exec gateway hermes webapp password --username hermes   # set once
docker compose up -d gateway
# open http://127.0.0.1:9120
```

The gateway serves it because `webapp.enabled` is set in `config/hermes-config.yaml`. The old dashboard on 9119 is deprecated.

Dashboard (optional, loopback only, needs `HERMES_DASHBOARD_BASIC_AUTH_*` in `.env`):

```sh
docker compose --profile dashboard up -d dashboard   # http://127.0.0.1:9119
```

## Checks

Run `bash scripts/check.sh` from the checkout with Docker, BuildKit and the Compose plugin available.
The first build downloads the runtime image, pinned CLIs and development dependencies.
GitHub Actions runs the same command on pushes and pull requests.

The script checks shell syntax, Compose configuration and tracked files. It builds a separate Docker
target with strict TypeScript and Pyright, then runs the checks with external networking disabled.
The test container gets a fresh Hermes home, no host mounts and no account credentials.

- Bootstrap must preserve local edits, Telegram allowlists and the OAuth token path.
- Hermes runs the receipt task against a scripted model and a local IMAP mailbox. A larger run checks
  pagination, parallel read-only fetches, deduplication and incomplete results.
- Two Hermes processes exercise confirmation, cancellation and replay through the plugin hooks.
  Recording tools capture outbound writes. The patched Bitrix24 MCP server runs separately against
  a local HTTPS service to verify request mapping and OAuth rotation across restarts.

## Layout

| Path | Purpose |
| --- | --- |
| `Dockerfile` | `nousresearch/hermes-agent` plus the pinned `himalaya` v3.0.0 CLI (sha256-checked) and `mcp-b24`, patched by `scripts/patch-mcp-b24.mts` |
| `scripts/patch-mcp-b24.mts` | Fixes mcp-b24 0.4.0 request mappings (user.add, sonet_group.create, calendar events/sections, disk storage list, crm.stagehistory.list) at image build |
| `plugins/jev-router/` | Hermes plugin: Jev routing before each turn, write and email-send approval gate, audit log. Mounted read-only into `/opt/data/plugins/jev-router` |
| `docker-compose.yml` | `gateway` (default) and `dashboard` (profile) services, image `anton-hermes:local` built from `Dockerfile` |
| `config/hermes-config.yaml` | seed config (model, provider) |
| `config/himalaya/config.example.toml` | seed for the Gmail account used by himalaya. Seeded to `data/hermes/.config/himalaya/config.toml` |
| `skills/himalaya-gmail/` | Hermes skill: read, search, draft and send Gmail through himalaya v3. Seeded to `data/hermes/skills/` |
| `skills/bitrix24-mcp/` | Hermes skill: Bitrix24 CRM, tasks, chats and staff through the mcp-b24 MCP server (`mcp_servers.bitrix24` in `config/hermes-config.yaml`) |
| `scripts/init.sh` | first-run setup: `.env`, `data/hermes`, seed config |
| `data/hermes/` | Hermes state (sessions, memory, skills). Gitignored. Mounted at `/opt/data` |
| `meetings/` | Meeting transcripts the client drops in by hand (text, no audio). Gitignored. Mounted read-only at `/opt/meetings` |
| `skills/meeting-transcripts/` | Hermes skill: finds and reads transcripts in `/opt/meetings` as context. Seeded to `data/hermes/skills/` by `init.sh` if absent |
| `.env` | secrets. Gitignored. Template: `.env.example` |

## Notes

- Container runs as your host uid/gid, so files under `data/hermes` stay editable from the host.
- `data/` sits on a bind mount, so SQLite runs in journal mode `DELETE` (Hermes warns about this on Docker Desktop/OrbStack). Fine for one gateway.
- Upstream image is large and pulled as-is. To build from source instead, use `build: https://github.com/NousResearch/hermes-agent.git` (15–45 min build).
- Secrets only in `.env` or the Hermes UI, never in config files or chat.
- Gmail via himalaya: test the account from the container with `docker compose run --rm --no-deps --user "$(id -u):$(id -g)" -e HOME=/opt/data --entrypoint himalaya gateway --account gmail envelope list`.
- The bundled `himalaya` skill documents v1 commands. Use `himalaya-gmail` for this v3 setup.
- For a read-only receipt ranking, run `docker compose exec -T gateway python3 /opt/data/skills/himalaya-gmail/scripts/receipts.py`. It searches Gmail All Mail, reads inline text and HTML in batches and reports coverage. Counts refer to receipt emails after removing known duplicates. On existing installs, merge changes to `skills/himalaya-gmail/SKILL.md` and copy its `scripts/` directory into `data/hermes/skills/himalaya-gmail/`. Bootstrap preserves existing skills.
