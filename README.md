<img src="assets/icon.svg" width="64" height="64" alt="">

# anton-hermes-automation

Dockerized [Hermes Agent](https://github.com/NousResearch/hermes-agent) for the Bitrix24 / Telegram / meetings automation project. Created in [T3 Code](https://t3.codes).

## Quick start

```sh
./scripts/init.sh                     # creates .env (uid/gid of you) and data/hermes/config.yaml
$EDITOR .env                          # OPENCODE_GO_API_KEY, TELEGRAM_BOT_TOKEN, TELEGRAM_ALLOWED_USERS
docker compose up -d gateway          # Telegram gateway (long polling, no inbound ports)
docker compose logs -f gateway
```

Model: `deepseek-v4.1-flash` via OpenCode Go, set in `config/hermes-config.yaml` (seeded to `data/hermes/config.yaml`). Change it with `docker compose exec gateway hermes model`.

Dashboard (optional, loopback only, needs `HERMES_DASHBOARD_BASIC_AUTH_*` in `.env`):

```sh
docker compose --profile dashboard up -d dashboard   # http://127.0.0.1:9119
```

## Layout

| Path | Purpose |
| --- | --- |
| `docker-compose.yml` | `gateway` (default) and `dashboard` (profile) services, image `nousresearch/hermes-agent` |
| `config/hermes-config.yaml` | seed config (model, provider) |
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
