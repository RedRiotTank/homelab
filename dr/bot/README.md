# dr-bot — unified infrastructure + DR Telegram bot

Telegram bot for alerts, infrastructure status and DR control. It runs on the
active control-plane candidate so it survives a drill of the primary/source
node, and it reuses the existing Telegram bot token and chat ID used by the
Alertmanager notification configuration. No new BotFather bot is required.

## Commands

Infrastructure commands:

- `/alerts`, `/containers`, `/backups`, `/verify`, `/silences`, `/status`,
  `/help`, `/id`

DR commands:

- `/dr` — help and buttons
- `/dr status`
- `/dr plan [node] [profile] [target]`
- `/dr approve <id> <node>`
- `/dr logs <id>`
- `/dr check <id> <service> [pass|fail] [note]`
- `/dr pass <id> PASS`
- `/dr fail <id> FAIL [reason]`
- `/dr shadow <id> SHADOW` — parallel shadow validation without stopping the source
- `/dr cutover <id> CUTOVER` — full cutover
- `/dr router <id> TARGET|SOURCE`
- `/dr abort <id>`
- `/dr recover <id> RECOVER [reason]`
- `/dr complete <id> <node> pass|fail`
- `/dr cancel <id>`, `/dr snooze [days]`, `/dr history`

Legacy `/dr_*` aliases are accepted for compatibility. DR commands call
`dr-controller` at `http://dr-controller:8787` on the `dr_internal` Docker
network and require `user_id` to be listed in `DR_ALLOWED_USER_IDS`. Shadow DR
never stops the source, never starts Tailscale on the target and never touches
the router; full cutover and `recover` require typed confirmation.

## Read-only dependencies

The bot does not hard-code a fixed topology. It reads `/opt/dr/config.yml`
through `DR_GLOBAL_CONFIG` and resolves endpoints for the configured
`bot.endpoints_node` (for example the observability/source node). Environment
variables remain a fallback:

```dotenv
DR_GLOBAL_CONFIG=/opt/dr/config.yml
ALERTMANAGER_URL=http://100.64.0.10:9093
PROMETHEUS_URL=http://100.64.0.10:9090
BACKREST_STATUS_URL=http://100.64.0.10:9797/status
BACKREST_VERIFY_STATUS_URL=http://100.64.0.10:9798/status
DR_CONTROLLER_URL=http://dr-controller:8787
```

Adding another node with observability/backups only requires adding its entry
under `nodes` in `/opt/dr/config.yml` and updating `bot.endpoints_node`; no bot
code change is needed. If the source node is off during a drill, read-only
infrastructure commands fail in a controlled way while DR commands continue
working from the control-plane candidate.

## Reusing the existing token with age

The token already exists in the Alertmanager Telegram YAML on the source node.
Encrypt it on the control-plane candidate:

```bash
# Create the age identity if it does not exist.
sudo apt-get install -y age
sudo install -d -m 700 /opt/dr/secrets
sudo age-keygen -o /opt/dr/secrets/age.key
sudo chmod 600 /opt/dr/secrets/age.key
AGE_RECIPIENT="$(sudo age-keygen -y /opt/dr/secrets/age.key)"

# Read the YAML from the source node and encrypt it on the control node.
ssh deploy@10.0.0.10 \
  'cat ~/alertmanager-telegram.local.yml' \
  | age -r "$AGE_RECIPIENT" -o /tmp/telegram-config.yml.age
sudo mv /tmp/telegram-config.yml.age /opt/dr/secrets/telegram-config.yml.age
sudo chmod 600 /opt/dr/secrets/telegram-config.yml.age
```

The bot and `dr-controller` read the same encrypted file:

```dotenv
DR_AGE_IDENTITY_FILE=/opt/dr/secrets/age.key
TELEGRAM_CONFIG_FILE=/opt/dr/secrets/telegram-config.yml.age
DR_TELEGRAM_CONFIG_FILE=/opt/dr/secrets/telegram-config.yml.age
```

Token and `chat_id` are decrypted in memory; no plaintext file is written inside
the container. To separate token and chat instead:

```dotenv
TELEGRAM_BOT_TOKEN_FILE=/opt/dr/secrets/telegram-token.age
TELEGRAM_CHAT_ID=-100...
```

Reusing the existing YAML is preferred because it preserves the same bot and
chat.

## Single-poller requirement

Telegram allows **one** process calling `getUpdates` per token. Two pollers get
`409 Conflict` and split commands unpredictably.

Required order:

1. Stop the former bot on the source node (if it still runs) and confirm no
   process remains:

   ```bash
   cd /opt/stacks/monitoring-stack-gpnc/core/monitoring-stack-gpnc
   docker compose --env-file /opt/dr/controller.env stop alertmanager-telegram-bot
   docker ps --filter name=alertmanager-telegram-bot
   ```

2. Deploy the monitoring stack without the old service. Alertmanager continues
   sending alerts with the same `ALERTMANAGER_CONFIG_FILE`; only the poller is
   removed.

3. Deploy the control-plane stack on the active candidate:

   ```bash
   cd /path/to/homelab/dr/controller
   sudo install -d -m 700 /opt/dr
   sudo cp .env.example /opt/dr/controller.env
   # edit /opt/dr/controller.env with TELEGRAM_CONFIG_FILE and DR_*_FILE paths
   docker compose --env-file /opt/dr/controller.env up -d --build
   docker compose --env-file /opt/dr/controller.env logs -f dr-bot
   ```

4. Verify only one poller is active:

   ```bash
   docker logs dr-bot --tail=50
   docker ps --filter name=alertmanager-telegram-bot
   ```

   If `409 Conflict` appears, stop the duplicate poller before continuing.

5. In Telegram, send `/start` and `/dr status`. The bot updates its command menu
   with `setMyCommands`.

## Main variables

| Variable | Purpose |
| --- | --- |
| `TELEGRAM_CONFIG_FILE` | age-encrypted Alertmanager YAML with bot token and chat ID. |
| `TELEGRAM_BOT_TOKEN_FILE` / `TELEGRAM_CHAT_ID` | Alternative to `TELEGRAM_CONFIG_FILE`. |
| `TELEGRAM_ALLOWED_CHAT_IDS` | Extra authorized chats; defaults to the YAML chat. |
| `DR_AGE_IDENTITY_FILE` | age identity used to decrypt secrets. |
| `DR_API_TOKEN_FILE` | Encrypted API token for `dr-controller`. |
| `DR_ALLOWED_USER_IDS` | Authorized users for DR commands. |
| `ALERTMANAGER_URL` | Source-node Alertmanager over Tailscale/private network. |
| `PROMETHEUS_URL` | Source-node Prometheus over Tailscale/private network. |
| `BACKREST_STATUS_URL` | Backrest exporter over Tailscale/private network. |
| `BACKREST_VERIFY_STATUS_URL` | `backrest-verify` over Tailscale/private network. |
| `DR_CONTROLLER_URL` | Local `dr-controller` API. |

## Tests

```bash
cd /path/to/homelab/dr/bot
make test
```

Tests cover the `/dr` parser and legacy aliases, that `/dr plan` only creates a
plan, that destructive actions are not executed in the bot, and that an
unauthorized user cannot reach the controller API.

## Security notes

- No token in Git; the YAML is encrypted with age.
- Only the active control-plane candidate runs the bot.
- `dr-bot` does not mount the Docker socket.
- The bot cannot create/delete silences; Alertmanager access is read-only.
- DR commands are restricted by `DR_ALLOWED_USER_IDS`.
