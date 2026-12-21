# DR controller

Control plane for the Disaster Recovery system. The Compose stack contains two
services:

- `dr-controller`: API, SQLite state, scheduler, metrics and audit.
- `dr-bot`: the unified infrastructure + DR Telegram bot. It is the only
  process performing long polling with the Telegram token.

`dr-controller` never mounts `docker.sock` and does not execute destructive work
itself. Stages, cutover, rollback and recover are executed by `dr-executor` on
the control-plane host through the local controller job API. The scheduler only
sends reminders; it never starts a drill automatically.

## Architecture

```text
control-plane candidate
├── dr-controller :8787
│   ├── API + /metrics
│   ├── SQLite /var/lib/dr/dr.db
│   ├── 2-month scheduler + state machine
│   ├── notifier (reminders only)
│   └── local executor job API (127.0.0.1:8788)
│
├── dr-bot
│   ├── same Telegram token/chat as the infrastructure bot
│   ├── infrastructure commands (/alerts, /containers, ...)
│   ├── DR commands (/dr ...)
│   └── only process with Telegram getUpdates
│
└── dr-executor (systemd, host process)
    └── runs drctl stage/shadow/cutover/rollback and controls Docker/libvirt/SSH
```

The bot reads read-only infrastructure endpoints from `/opt/dr/config.yml`
through `DR_GLOBAL_CONFIG` and `bot.endpoints_node`. If the primary/source node
is powered off during a drill, read-only infrastructure commands fail in a
controlled way while DR commands continue working because the control plane lives
on another candidate.

## N-node control plane

`/opt/dr/config.yml` defines ordered candidates, priorities, SSH details,
state/secrets locations, API/health URLs and read-only endpoints per node.
`dr-controller` and `dr-bot` must run on only one candidate at a time.

```bash
cd /path/to/homelab
python3 dr/handover/handover.py ensure --target-node <node>
python3 dr/handover/handover.py return-to-primary
```

`ensure --target-node <node>` moves the control plane away from the node that is
about to be frozen when the control currently runs there; it also stops any
orphan poller on the target as an anti-collision guard. Passives keep the repo,
Compose file, built images and encrypted secrets ready with containers stopped.
See [`../handover/README.md`](../handover/README.md).

## Reusing the existing Telegram bot (no BotFather bot needed)

The bot token and `chat_id` already exist in the Alertmanager Telegram config on
the source node. Copy them to the control-plane candidate encrypted with `age`:

```bash
sudo apt-get update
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

# API token for drctl/curl and dr-bot.
openssl rand -hex 32 | age -r "$AGE_RECIPIENT" -o /tmp/dr-api.token.age
sudo mv /tmp/dr-api.token.age /opt/dr/secrets/dr-api.token.age
sudo chmod 600 /opt/dr/secrets/dr-api.token.age
```

`dr-controller` and `dr-bot` decrypt the YAML in memory to obtain `bot_token`
and `chat_id`; no plaintext copy is written inside the containers.

## Single Telegram poller

Telegram allows one `getUpdates` consumer per token. Two pollers cause
`409 Conflict` and unpredictable command delivery. Before starting `dr-bot`,
stop and remove the former `alertmanager-telegram-bot` service from the
monitoring stack, then deploy the monitoring stack without it. Alertmanager keeps
sending alerts with the same `ALERTMANAGER_CONFIG_FILE`.

## Configure and start

```bash
cd /path/to/homelab/dr/controller
sudo install -d -m 700 /opt/dr
sudo cp .env.example /opt/dr/controller.env
sudo chown deploy:deploy /opt/dr/controller.env
$EDITOR /opt/dr/controller.env
```

Important values:

```dotenv
DR_BIND_IP=100.64.0.11
DR_PUBLISH_PORT=8787
DR_LOCAL_BIND_IP=127.0.0.1
DR_LOCAL_PUBLISH_PORT=8788
DR_SECRETS_DIR=/opt/dr/secrets
DR_AGE_IDENTITY_FILE=/opt/dr/secrets/age.key
DR_GLOBAL_CONFIG=/opt/dr/config.yml
DR_TELEGRAM_CONFIG_FILE=/opt/dr/secrets/telegram-config.yml.age
TELEGRAM_CONFIG_FILE=/opt/dr/secrets/telegram-config.yml.age
DR_API_TOKEN_FILE=/opt/dr/secrets/dr-api.token.age
DR_ALLOWED_USER_IDS=<authorized-telegram-user-id>
DR_DEFAULT_NODE=<node-id>
DR_DEFAULT_TARGET=crimson-kvm
```

The Compose stack starts `dr-controller` and `dr-bot` on the `dr_internal`
network. Only `dr-controller` publishes `DR_BIND_IP:8787` (LAN/Tailscale) and a
loopback port `127.0.0.1:8788` for the local executor; `dr-bot` publishes no
ports.

```bash
docker compose --env-file /opt/dr/controller.env up -d --build
docker compose --env-file /opt/dr/controller.env ps
docker compose --env-file /opt/dr/controller.env logs -f --tail=100
```

### Passive candidate

On a passive candidate use the same repo and Compose file with that node's
`DR_BIND_IP`; build images and keep containers stopped:

```bash
cd /path/to/homelab/dr/controller
# /opt/dr/controller.env has DR_BIND_IP for this node
docker compose --env-file /opt/dr/controller.env up -d --build
docker compose --env-file /opt/dr/controller.env stop dr-bot dr-controller
docker compose --env-file /opt/dr/controller.env ps
```

Encrypted secrets and the age identity must also exist on the passive candidate.
With `restart: unless-stopped`, a manually stopped container does not start on
Docker restart. Verify:

```bash
curl http://<control-node>:8787/healthz
curl http://<control-node>:8787/metrics | head
docker logs dr-bot --tail=50
```

## Bot commands

Infrastructure commands:

```text
/start /help /alerts /containers /backups /verify /silences /status /id
```

DR commands:

```text
/dr                              # help + buttons
/dr status                       # countdown, state, active drill
/dr plan [node] [profile] [target]
/dr approve <id> <node>          # approve and start staging
/dr shadow <id> SHADOW           # parallel shadow validation
/dr cutover <id> CUTOVER         # full cutover (second confirmation)
/dr router <id> TARGET|SOURCE    # confirm manual DNAT change
/dr check <id> <service> [pass|fail] [note]
/dr pass <id> PASS
/dr fail <id> FAIL [reason]
/dr abort <id>
/dr recover <id> RECOVER [reason]
/dr logs <id>
/dr complete <id> <node> pass|fail
/dr cancel <id>
/dr snooze [days]
/dr history
```

Legacy `/dr_*` aliases remain accepted for compatibility. `/dr plan` only creates
an `AWAITING_APPROVAL` plan; nothing executes until explicit approval and typed
node-name confirmation. `dr-bot` calls `dr-controller` on
`http://dr-controller:8787` over the `dr_internal` network and requires the
Telegram `user_id` to be listed in `DR_ALLOWED_USER_IDS`.

## API examples

```bash
API_TOKEN="$(sudo age -d -i /opt/dr/secrets/age.key /opt/dr/secrets/dr-api.token.age)"

curl -H "Authorization: Bearer $API_TOKEN" \
  http://<control-node>:8787/api/v1/status

curl -X POST \
  -H "Authorization: Bearer $API_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"node":"<node>","profile":"drill-core","target":"crimson-kvm","requested_by":123456789}' \
  http://<control-node>:8787/api/v1/drills
```

Approval requires `confirm` equal to the node name:

```bash
curl -X POST \
  -H "Authorization: Bearer $API_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"user_id":123456789,"confirm":"<node>"}' \
  http://<control-node>:8787/api/v1/drills/<id>/approve
```

The executor API is available on loopback:

```text
POST /api/v1/executor/claim
POST /api/v1/executor/heartbeat
POST /api/v1/executor/jobs/<id>/event
POST /api/v1/executor/jobs/<id>/finish
```

`dr-controller` refuses to advance when `dr-executor` is offline
(`dr_executor_online == 0`).

## Read-only dependencies on the source/observability node

The unified bot needs read-only HTTP access to these services from the
control-plane candidate over the private/Tailscale network:

| Service | Example URL | Exposure |
| --- | --- | --- |
| Alertmanager | `http://<source-tailnet-ip>:9093` | Bind monitoring port to the Tailnet IP. |
| Prometheus | `http://<source-tailnet-ip>:9090` | Bind monitoring port to the Tailnet IP. |
| Backrest exporter | `http://<source-tailnet-ip>:9797/status` | Set `BACKREST_EXPORTER_BIND`. |
| Backrest verify | `http://<source-tailnet-ip>:9798/status` | Set `BACKREST_VERIFY_BIND`. |

An equivalent read-only proxy or SSH tunnel can be used instead. During a
primary/source drill these endpoints are unavailable by design; DR commands keep
working.

## Prometheus and Grafana

Prometheus scrapes every control-plane candidate (`dr-controller` job on port
`8787`); only the active candidate responds. `DRControllerDown` uses
`max(up{job="dr-controller"})` so a passive candidate being down does not alert.

Metrics include: `dr_next_due_timestamp_seconds`, `dr_days_remaining`,
`dr_state{state="..."}`, `dr_active_drill`, `dr_drills_total{status}`,
`dr_last_successful_drill_timestamp_seconds`, `dr_last_reminder_timestamp_seconds`,
`dr_reminders_sent_total`, `dr_snoozed_until_timestamp_seconds`,
`dr_validation_window_hours`, `dr_interval_months`, `dr_controller_up`,
`dr_bot_enabled`, `dr_executor_online`.

The Grafana dashboard `backup-verification` includes the DR section
(countdown, state, last success and links to the bot/API); replace any
`REPLACE_DR_BOT` placeholder with the real bot username. Do not embed long-lived
tokens in dashboards.

## `drctl`

`drctl` is the idempotent orchestration CLI used by `dr-executor` and manually
by operators:

```bash
python3 dr/controller/drctl images export \
  --manifest /opt/dr/images/manifest.yml \
  --cache /opt/dr/images/cache \
  --profile drill-core

python3 dr/controller/drctl stage \
  --node <node> --profile drill-core --target crimson-kvm \
  --repo remote-primary --dry-run --cleanup

python3 dr/controller/drctl cutover|rollback|start-source|verify-ingress|recover \
  --node <node> --profile drill-core --target crimson-kvm \
  --drill-id <id> --dry-run

python3 dr/controller/drctl shadow-start|shadow-cleanup \
  --node <node> --drill-id <id> --dry-run
```

- `images export` runs `docker save` into `/opt/dr/images/cache` and updates the
  local manifest with SHA-256 and size.
- `stage --dry-run` generates the complete plan without touching source,
  hypervisor or VM.
- `--cleanup` destroys the VM and restores hypervisor services on completion.
- `--keep` leaves the VM in place for shadow validation or cutover.
- `stage` and other mutating actions are never started by the scheduler or bot;
  they require explicit operator execution through the controller/executor.

Target provisioning notes:

- Cloud-init seed is a FAT16 image labeled `CIDATA` attached as a virtio disk;
  the `cloud-localds` ISO is kept only as an audit artifact because the
  hypervisor's `ds-identify` did not detect it as a CD-ROM.
- Target network config matches `en*` without `set-name` so
  `systemd-networkd` applies the static address on first boot.
- Docker volume restores copy directly into the volume's `_data` directory.
- The image cache contains every image needed by the `drill-core` stacks so
  staging does not depend on registry pulls.
- Reports include phase durations, per-step status/duration, smoke-test results
  and the failed step when applicable.

### Shadow DR

After a target is `STAGED`, shadow validation runs in parallel without stopping
the source or changing the router:

- Publishes `dr-<service>.<zone>` aliases in the target NPM, regenerates its
  Nginx `.conf` files and reloads OpenResty.
- Adds temporary AdGuard rewrites with exact exception rules so `dr-*` resolves
  only to the target IP.
- Adjusts only public `dr-*` URLs in target `.env` files when allowed by the
  profile.
- Runs exact DNS checks and `curl -kI https://...` smoke checks before opening
  manual validation.
- Does not stop `redserver`, does not start Tailscale on the target and does not
  touch router/DNAT.
- On pass/fail/abort/expiry, cleanup removes DNS rewrites/exceptions, NPM
  aliases and `.conf` files, restores `.env`, destroys the VM and restores
  hypervisor services. The source stays online.

### Cutover safeguards

- Rollback does not destroy the VM or start Jellyfin until `source_healthy`.
- If the source does not recover, the target stays alive and the drill enters
  `FAILED_SAFE`.
- Router DNAT is confirmed with a typed command; a 15-minute timeout triggers
  rollback.
- AdGuard rules are updated with an exact snapshot and atomic restore on failure.
- The target starts with side effects blocked: no Backrest schedules, no
  Alertmanager, no DDNS until the identity/cutover sequence.
- `recover` is for a real disaster: no rollback and permanent DNS/router update.

## Tests

```bash
cd /path/to/homelab/dr/controller && make test
cd /path/to/homelab/dr/bot && make test
cd /path/to/homelab/dr/handover && make test
```

Tests cover, among other things: the scheduler never creates a drill; plans only
come from explicit calls; approval requires an authorized user and typed
confirmation; the API requires a Bearer token and returns `401` without one; and
manual `pass`/`fail` results update the counter correctly.

## Troubleshooting

| Symptom | Likely cause | Action |
| --- | --- | --- |
| `409 Conflict` in `dr-bot` | Another bot is polling the same token | Stop the old `alertmanager-telegram-bot` or duplicate bot instance. |
| `bot disabled` | Missing token/chat in encrypted YAML | Check `TELEGRAM_CONFIG_FILE` and `DR_AGE_IDENTITY_FILE`. |
| `401` from API | Missing/invalid Bearer token | Use `Authorization: Bearer $API_TOKEN`. |
| `age could not decrypt` | Wrong age identity | Verify `/opt/dr/secrets/age.key`. |
| No reminders | State `idle` or snoozed | Check `/dr status` and dates. |
| `dr_executor_online == 0` | Executor service stopped/stale | Check `dr-executor.service` and heartbeat. |
| Prometheus does not scrape | Wrong `DR_BIND_IP`/port | Check `/opt/dr/controller.env` and container status. |
| `/alerts` fails | Source node or Tailscale down | Expected during a source drill; DR commands still work. |
