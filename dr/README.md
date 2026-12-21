# DR — Disaster Recovery

Disaster Recovery (DR) for the homelab: restore the primary node from
Backrest/Restic backups on a clean VM/host, validate the result, optionally
switch ingress to the restored target, and roll back safely. The control plane
runs outside the node that is being tested and is independent of normal
operation.

The real, site-specific configuration (node profiles, global inventory, secrets,
image manifest and reports) lives outside Git under `/opt/dr`. This repository
contains the orchestration code, templates and documentation.

## Layout

| Path | Purpose |
| --- | --- |
| `controller/` | `dr-controller` (API, SQLite state, scheduler, metrics) and its Compose file; `drctl` CLI. See [`controller/README.md`](controller/README.md). |
| `bot/` | `dr-bot`: unified Telegram infrastructure + DR bot running on the active control-plane candidate. See [`bot/README.md`](bot/README.md). |
| `executor/` | `dr-executor`: local systemd service on the active control-plane host that executes `drctl stage/cutover/rollback`. See [`executor/README.md`](executor/README.md). |
| `handover/` | `handover.py`: moves the control plane (SQLite state, encrypted secrets, polling) between candidates. See [`handover/README.md`](handover/README.md). |
| `images/` | Local Docker image manifest template and export/load tooling. See [`images/README.md`](images/README.md). |
| `nodes/node.example.yml` | Node profile template; real profiles live in `/opt/dr/nodes/<node>.yml`. |
| `config.example.yml` | Global N-node inventory template; real file lives in `/opt/dr/config.yml`. |
| `controller/.env.example` | Controller/bot environment template. |
| `executor/dr-executor.env.example` | Executor environment template. |
| `executor/dr-executor.service.example` | systemd unit template for the executor. |

## Architecture and design decisions

Components:

| Component | Location | Responsibility |
| --- | --- | --- |
| `dr-controller` | Active control-plane candidate | API, scheduler, state machine, SQLite, metrics, audit; never mounts `docker.sock`. |
| `dr-bot` | Active control-plane candidate | Unified Telegram bot; the only process calling `getUpdates` for the bot token. |
| `drctl` | Active control-plane host | Idempotent CLI for preflight, stage, shadow validation, cutover, rollback and recover. |
| `dr-executor` | Active control-plane host (systemd) | Local job executor with permissions for Docker, libvirt and SSH. |
| `handover.py` | Control-plane host | Moves controller/bot state and polling between candidates. |
| Stable AdGuard | Control-plane candidate | Internal LAN DNS with split-horizon rules and a local API used by `drctl`. |
| Target VM | KVM hypervisor or external SSH | Clean target where the primary node is restored; selectable per profile/runtime. |
| Node profiles | `/opt/dr/nodes/*.yml` | Declarative source for source/target, backups, restore, services, ingress, validation and side effects. |
| Global config | `/opt/dr/config.yml` | N-node inventory, priorities, endpoints, bot endpoint node and handover rules. |
| Secrets | Control-plane candidates | Encrypted with `age` or `systemd-creds`; never committed to Git. |

```text
                  Telegram / API / Grafana links
                              |
              +---------------v----------------+
              | Active control-plane candidate |
              |  dr-controller :8787           |
              |  dr-bot (Telegram)             |
              |  dr-executor (systemd)         |
              |  stable AdGuard + API          |
              |  age-encrypted secrets         |
              +-------+----------------+-------+
                      | SSH/Docker     | API/DNS/SSH
                      v                v
               +--------------+  +----------------+
               | Clean target |  | Source node    |
               | restore,     |  | freeze/stop,   |
               | start, smoke |  | rollback       |
               +------+-------+  +--------+-------+
                      |                   |
                      +---------+---------+
                                v
                    Backrest/Restic repositories
                    remote-primary / remote-secondary / local
```

Key decisions and rationale:

- **Control plane off the tested node.** `dr-controller`, `dr-bot` and stable
  AdGuard live on a separate candidate, so a drill that stops the primary node
  does not stop orchestration, DNS or Telegram access.
- **Mobile N-node control plane.** `/opt/dr/config.yml` lists candidates by
  priority. Only the healthy candidate with the lowest priority runs
  controller/bot; passive candidates keep the repo, Compose file, images and
  encrypted secrets ready with containers stopped.
- **No automatic drills.** The scheduler tracks the 2-month interval and sends
  reminders (T-14, T-7, T-1, then every 3 days when overdue). It never starts a
  drill; a plan is created only by an explicit operator/API request.
- **Two-step human authorization.** A plan starts in `AWAITING_APPROVAL`;
  approval requires an authorized user and typed confirmation of the node name.
  Cutover requires a second independent confirmation.
- **Fail-safe rollback.** Restore into a clean target first. The VM is not
  destroyed and the source is not resumed until the source is verified healthy
  after rollback. If the source fails to recover, the target is kept in
  `FAILED_SAFE` for diagnosis.
- **Authoritative backup repository.** `remote-primary` is used by default;
  `remote-secondary` is the fallback. Snapshots must be present and no older
  than 36 h. A fresh backup is only taken when explicitly requested and only if
  the source and Backrest are healthy. Restore operations are read-only and use
  `--no-lock`.
- **Restore profiles.** `drill-core` is the default: Core configuration, small
  state and database dumps, without HeavyData or regenerable data. `standard`,
  `full` and `recover` add more data as required.
- **Side-effect isolation.** While staged, the target runs with Backrest
  schedules, exporters, Cloudflare DDNS, Tailscale on the production identity,
  Komodo periphery, Alertmanager/telegram pollers, rclone media jobs and host
  timers disabled or silenced. NPM, AdGuard (under test), Headscale and
  monitoring may run for local smoke tests without writing to backup
  repositories.
- **Stable DNS on the control node.** AdGuard for the LAN runs on the
  control-plane candidate, outside the node under test. `drctl` updates only its
  own marked split-horizon rule during cutover/rollback using snapshots and
  atomic API updates.
- **Guided router change.** The edge router has no reliable API. DNAT 80/443 is
  changed manually and confirmed from Telegram; the state machine waits for that
  confirmation and rolls back on timeout. Cloudflare is unchanged when the
  target uses the same public WAN/IP; an external target with a different IP can
  update the apex through the Cloudflare API and wait for TTL.
- **Secrets outside Git.** Restic passwords, `rclone.conf`, Telegram token/chat
  ID, AdGuard API credentials, Cloudflare token, SSH keys and Komodo secrets are
  stored encrypted on control-plane candidates and in the offline VeraCrypt
  recovery kit.
- **Audit trail.** Every drill writes JSON and Markdown reports locally with
  snapshot IDs, timestamps, step durations, checks, manual validation, DNS/router
  changes, incidents and operator approvals. Reports are not committed by
  default.
- **Local images.** Images without a registry are exported with `docker save`
  into an encrypted cache and tracked in `/opt/dr/images/manifest.yml`; stage
  loads and checksum-verifies them on the target.
- **Files on Host stacks** (`/opt/compose`: `fiscus-demo`, `portfolio`,
  `pseudorandomometricsequencesapi`) remain outside Git by explicit decision and
  are covered by the local backup/image workflow; they are tracked as a coverage
  gap in the DR matrix until their images are present in the target cache.
- **Other limitations by design:** no active-active DNS/ingress, no automated
  router control, no restore of media/ROMs/torrents/regenerable metadata or
  historical Prometheus/Loki data, and host-level services outside Docker are
  handled manually.

## Network and DNS model

Example addressing (use the real values in `/opt/dr/nodes/*.yml`):

| Role | LAN | Tailscale | Notes |
| --- | --- | --- | --- |
| Primary/source | `10.0.0.10` | `100.64.0.10` | Node under test. |
| Control/edge | `10.0.0.11` | `100.64.0.11` | Controller, stable AdGuard, hypervisor. |
| Target VM | `10.0.0.50` | `100.64.0.10` only after cutover | Tailscale disabled or separate staging identity during stage. |
| Router | `10.0.0.1` | — | Manual DNAT 80/443. |
| Public IP | `203.0.113.10` | — | Cloudflare apex `A`, small TTL. |

Network rules:

- The target receives no public traffic until cutover.
- Target SSH is allowed only from the control-plane host/management network.
- Source and target must not share the same LAN IP or MAC at the same time.
- The target must not update Cloudflare DDNS or start Tailscale with the
  production identity until the source is frozen.

AdGuard stable rules managed by `drctl` rewrite the service domain for Tailscale
clients, Docker clients and LAN clients to the active node. Only the LAN rule
changes during cutover and is restored on rollback. Headscale
`nameservers.global` points to the stable AdGuard on the control node. The
AdGuard inside the target is a service under test, not the LAN resolver. A
public-hairpin DNS fallback is possible for emergencies but requires validating
each service path first.

## Backups, profiles and coverage

| Repository | Contents | Use |
| --- | --- | --- |
| `remote-primary` | Core + HeavyData | Default real DR and drill repository. |
| `remote-secondary` | Core + HeavyData | Alternate cloud copy if `remote-primary` fails. |
| `local-repo` | Core | Fast local drill; not sufficient alone for host loss. |

Restore profiles:

| Profile | Core | HeavyData | Regenerable | Use |
| --- | --- | --- | --- | --- |
| `drill-core` | Yes | No | No | Default periodic fast drill; all Git-managed stacks operational. |
| `standard` | Yes | Selected | No | More realistic drill with selected user data. |
| `full` | Yes | Yes | On demand | Deep drill. |
| `recover` | Per incident | Per RPO | Per service | Real disaster; no rollback. |

Coverage model:

| Layer | Example data | Strategy | Coverage |
| --- | --- | --- | --- |
| Small configuration | `.env`, Compose, systemd, cron | Backrest Core | Covered |
| Small volumes | Application state | Backrest Core | Covered |
| Databases | Logical dumps / consistent SQLite | Pre-backup hooks | Covered |
| Heavy user data | Nextcloud files, Minecraft, MinIO | HeavyData plan | Plan/partial |
| Secrets | Tokens, SSH keys, rclone | Recovery kit + age | Covered outside Git |
| Host configuration | Network, disks, firewall | Selective VM-safe whitelist | Partial |
| Ingress/DNS/router | Public DNS, NAT, certificates | Restore + manual steps | Partial |
| Local images | Builds without registry | Encrypted export / registry | Partial |

Coverage rules:

- Backups are only considered covered once restored and validated.
- Database dumps must be consistent and have a documented maximum age.
- Secrets never go into Git; they live in the recovery kit or encrypted
  control-plane secrets.
- Images without a registry must be exported or published to a registry.
- Host configuration tied to physical disks/interfaces must not be restored
  verbatim into a VM.
- Regenerable data is excluded from the minimal profile and documented as such.

A `drill-core` drill is valid when Core is restored, Docker services start,
databases are imported and validated, ingress/DNS/NPM/Headscale are restored,
manual validation is completed, rollback leaves the source healthy with no data
loss, and the report records snapshots, RPO/RTO and gaps. Per-service coverage is
tracked in the local matrix `/opt/dr/coverage-matrix.local.md`.

## State machine and flows

```text
IDLE -> DUE -> AWAITING_APPROVAL -> PREFLIGHT -> STAGING -> STAGED
                                                               |\
                         +-------------------------------------+ \
                         | shadow validation                    \ cutover
                         v                                       v
                 AWAITING_SHADOW_VALIDATION               CUTTING_OVER
                         |                                       |
                         v                                       v
                 SHADOW_CLEANING / COMPLETED          AWAITING_ROUTER
                                                               |
                                                               v
                                                      VERIFYING_INGRESS
                                                               |
                                                               v
                                                      AWAITING_VALIDATION
                                                               |
                                           +-------------------+----------------+
                                           |                                    |
                                           v                                    v
                                      ROLLING_BACK                         RECOVERING
                                           |                                    |
                                           v                                    v
                                   VERIFYING_SOURCE                     COMPLETED / FAILED
                                           |
                                +----------+----------+
                                |                     |
                                v                     v
                            COMPLETED             FAILED_SAFE
```

Additional states include `AWAITING_SHADOW_VALIDATION`, `SHADOW_STARTING`,
`SHADOW_CLEANING`, `VERIFYING_SOURCE`, `AWAITING_ROUTER`, `VERIFYING_INGRESS`,
`ROLLING_BACK`, `AWAITING_ROUTER_BACK`, `FAILED_SAFE`, `RECOVERED`.

Flows:

1. **Reminders.** Interval is 2 months in `Europe/Madrid`; reminders at T-14,
   T-7, T-1 and every 3 days while overdue. Active drills suppress overdue
   reminders. Only a successful completed drill resets the counter.
2. **Plan and approval.** An operator creates a plan (Telegram/Web/API) with
   node, profile, target, repository and snapshot details. Approval requires an
   authorized user and the exact node name; it does not start cutover.
3. **Preflight.** Blocking checks: no other active drill; target SSH/sudo/Docker/
   restic/rclone/disk; distinct target/source IP and MAC; repository accessible
   and Core snapshot present and < 36 h old; database dumps present; secrets
   available; source healthy; no active Backrest operation. Warnings include a
   failed or missing last verification, unexported local images, Files on Host
   stacks, tight control-node capacity and unverified DNS/router.
4. **Stage.** Bootstraps the target (Docker, clients, timezone, hostname, SSH),
   creates external networks/volumes, restores Core, restores `_data` volumes
   and staged configuration (without Docker `metadata.db`), imports database
   dumps, starts stacks in the required order in isolated mode, runs smoke tests
   and notifies that the target is ready.
5. **Shadow validation.** Publishes `dr-<service>.<zone>` aliases in the
   target's NPM, regenerates Nginx configs, adds temporary AdGuard rewrites with
   exact exceptions so `dr-*` resolves only to the target, adjusts only public
   `dr-*` URLs in target `.env` when allowed, and checks exact DNS and
   `curl -kI https://...` before manual validation. It does not stop the source,
   does not start Tailscale on the target and does not touch the router. On
   pass/fail/abort/expiry, cleanup removes rewrites and NPM aliases, restores
   `.env`, destroys the VM and restores hypervisor services.
6. **Cutover.** Requires a second confirmation. If the control plane runs on the
   target node, handover moves it to the next healthy candidate first. The source
   is frozen in reverse order while SSH stays available; the router DNAT is
   changed manually and confirmed; stable AdGuard LAN rule is updated atomically;
   Tailscale starts on the target with a single identity; NPM/TLS and external
   URLs are verified; external smoke tests run before entering the validation
   window.
7. **Manual validation.** Default window 72 h with reminders at 24 h and 6 h
   before expiry. Actions: pass, fail, extend 24 h or abort. Pass/fail trigger
   rollback; timeout rolls back automatically when configured. Validation is
   read-only by default. Minimum checklist covers containers, monitoring,
   Vaultwarden, Nextcloud (when included), Romm, AppFlowy, Homarr, Bookshelf,
   *arr, Komodo, AdGuard, Headscale, Backrest and absence of alert storms.
8. **Rollback.** Stops target side effects and target, restores AdGuard LAN rule
   and router DNAT, restarts host services/Docker/stacks on the source, runs
   source smoke tests and only destroys the VM after the source is healthy.
   Then `handover.py return-to-primary` restores the control plane to the
   highest-priority healthy candidate and the report is generated.
9. **Recover.** For a real disaster there is no rollback: the target is promoted
   to production, DNS/router changes are made permanent, the incident and
   measured RTO/RPO are recorded and source rebuild is planned separately.

## Security and observability

- Secrets are encrypted with `age` or `systemd-creds`, mode `0600`, never in
  Git, profiles, reports or Telegram.
- Required credentials: Restic repository password(s), `rclone.conf`, Telegram
  bot token/chat ID, AdGuard API credentials, optional Cloudflare DNS token,
  SSH keys for source/target, and the recovery-kit fallback.
- The target uses an ephemeral or dedicated SSH key revoked when destroyed.
- The controller API listens only on the private/Tailscale network, not the
  Internet. Destructive actions require an authorized user ID and typed
  confirmation.
- Each transition records operator, timestamp and drill ID in the audit
  database/report.

Controller metrics (`dr-controller:8787/metrics`): `dr_controller_up`,
`dr_state{state}`, `dr_active_drill`, `dr_last_successful_drill_timestamp_seconds`,
`dr_next_due_timestamp_seconds`, `dr_days_remaining`, `dr_drills_total{status}`,
`dr_reminders_sent_total`, `dr_last_reminder_timestamp_seconds`,
`dr_snoozed_until_timestamp_seconds`, `dr_validation_window_hours`,
`dr_interval_months`, `dr_bot_enabled`, `dr_executor_online`.

Prometheus scrapes all control-plane candidates; only the active one responds.
`DRControllerDown` uses `max(up{job="dr-controller"})`, so a passive candidate
being down does not alert. Alert set: `DRDrillOverdue`, `DRControllerDown`,
`DRDrillStuck`, `DRDrillAwaitingApproval`, `DRDrillAwaitingValidation`,
`DRTargetUnhealthy`, `DRSourceUnhealthy`, `DRValidationExpiring`. The existing
Grafana `backup-verification` dashboard includes a DR section with countdown,
state, last success and links to the bot/API without embedding long-lived tokens.

## Operations and ports

See [`controller/README.md`](controller/README.md), [`bot/README.md`](bot/README.md),
[`executor/README.md`](executor/README.md) and [`handover/README.md`](handover/README.md).

| Service | Port/endpoint | Notes |
| --- | --- | --- |
| NPM | 80/443 public; 81 admin | TLS; proxy hosts restored. |
| AdGuard | 53 tcp/udp; API `127.0.0.1:8053` | Stable on control node; local API. |
| Backrest | 9898 | UI/API; schedules disabled on target. |
| `backrest-verify` | 9798 | Metrics/status. |
| `dr-controller` | 8787 | API/metrics; LAN/Tailscale. |
| `dr-executor` | 8788 loopback | Local controller job API. |
| Prometheus | 9090 | Local/edge scrape. |
| Grafana | 3000 | Dashboard. |
| Headscale | 8080 | VPN control. |
| Vaultwarden/Nextcloud/Romm | 80/8080 | Through NPM. |
| Jellyfin | 8096 | On edge/control node; through NPM. |

Primary node startup order (reverse for shutdown):

1. External networks/volumes (`proxy_net`, `monitoring`, monitoring volumes).
2. `proxy-stack`.
3. `monitoring-stack-gpnc`.
4. `adguard`.
5. `headscale` + `headplane`.
6. `komodo` + `komodo-mongo` (restore MongoDB before starting Komodo).
7. `vaultwarden`.
8. `backrest` (schedules disabled on target).
9. `nextcloud` (database first, then application).
10. `romm` (database first, then application).
11. `appflowy` (PostgreSQL first, then application).
12. Remaining applications (`arr-stack`, `bookshelf`, `homarr`, `portfolio`,
    `pseudorandomometricsequencesapi`, `fiscus-demo`).
13. `tailscale-client` only during cutover.

## Failure handling

| Failure | Behavior |
| --- | --- |
| Preflight fails | Nothing is touched; operator is notified. |
| Stage fails | Target is destroyed; source remains intact. |
| Cutover fails | Roll back to source; keep target for diagnosis. |
| Validation fails | Roll back and record the cause. |
| Validation timeout | Automatic rollback when configured; otherwise alert and wait. |
| Rollback fails | Keep target alive; alert; do not destroy the VM. |
| Source does not start after rollback | Keep target; manual intervention. |
| Controller stops | State is persisted; resume with confirmation/manual runbook. |
| Router change not confirmed | Drill waits; not considered successful. |
| Duplicate Tailscale identity | Stop target; re-authenticate with pre-auth key; retry. |
| Repository unreachable | Try alternate repository; abort if none work. |
| Stale snapshots | Block or require explicit `--fresh-backup`. |

## Clean-host recovery runbook

Use this procedure to rebuild the primary node on a clean host after loss of the
primary server. It assumes the offline VeraCrypt recovery kit is available and
the Backrest/Restic repositories are reachable. Exercise the runbook on a
disposable VM/host before relying on it in a real incident.

### Scope and assumptions

| Item | Value |
| --- | --- |
| RPO | 24 hours (database dumps at most 6 h old inside a snapshot) |
| RTO target | 4–8 hours |
| Primary host | `primary-node` (Linux, Docker Compose, `/srv` on the large data disk) |
| Edge/control host | `edge-node` (Tailscale/Headscale client, Komodo periphery, monitoring agent) |
| Domain | `example.com` (Cloudflare) |
| Repositories | `local-repo`, `remote-primary`, `remote-secondary` |
| Recovery kit | VeraCrypt USB with Restic password(s) and `rclone.conf` |

### Recovery kit checklist

- Restic repository password(s) for all three repositories.
- `rclone.conf` with `remote-primary` and `remote-secondary` remotes.
- Repository URIs and a recent Backrest config export.
- GitHub access for the homelab repository (SSH key or token).
- Cloudflare account access and the `CF_API_TOKEN` used by DDNS.
- Telegram bot token and chat ID (also inside backup, but useful immediately).
- Komodo passkey and `KOMODO_JWT_SECRET` (also in `/opt/core/komodo/.env`).
- This runbook and a known-good snapshot ID/date.

If the recovery kit cannot be read, stop: repositories cannot be opened without
the Restic password.

### Decision tree

| Situation | Action |
| --- | --- |
| Disk failure, host intact | Replace disk; restore latest local/remote snapshot. |
| Host lost/stolen/unrecoverable | Run this full procedure on a new host. |
| Ransomware/destructive change | Isolate host, preserve evidence, restore snapshot older than compromise. |
| Single service damaged | Restore that service's files/volume only. |
| Cloud repo unavailable | Use other cloud repo or local repo (local lacks `nextcloud_data`). |
| Local repo unavailable | Use either cloud repo (both include Core and HeavyData). |

### 1. Declare and contain

1. Record incident start time and chosen recovery point.
2. Disconnect a compromised running host from the network.
3. Do not start new backups over an affected repository.
4. Record intended snapshot ID, timestamp and repository.
5. Keep timing notes for the post-recovery report.

### 2. Provision the replacement host

1. Install Debian 12 or current stable equivalent.
2. Create user `deploy` with matching UID/GID where possible (`1001:1001` is
   used by several bind-mounted services).
3. Install Docker Engine and Docker Compose plugin.
4. Install recovery tooling: `restic`, `rclone`, `rsync`, `sqlite3`,
   `postgresql-client`, `jq`.
5. Prepare disks: `/srv` on the large data disk; root filesystem with room for
   Docker images and restored `/var/lib/docker/volumes`.
6. Set timezone `Europe/Madrid`, NTP and hostname.
7. Recreate SSH access for `deploy`.
8. Do not copy `/etc/machine-id`, `/etc/docker/key.json` or old SSH host keys;
   generate new ones.
9. Install host prerequisites not in backup: `pm2` if used, `rclone` if
   `rclone-media.service` is used, firewall rules, GPU/transcoding drivers for
   Jellyfin if applicable.
10. Create external networks only through their owning stacks: `proxy_net`
    (`proxy-stack`), `monitoring` (`monitoring-stack-gpnc`),
    `headscale_internal`, `komodo_internal`.

### 3. Access the repositories

Mount the VeraCrypt USB and export secrets only in the current shell:

```bash
export RESTIC_PASSWORD='<from the recovery kit>'
export RCLONE_CONFIG=/run/media/deploy/<usb>/rclone.conf
restic -r /srv/backups/backrest_repo snapshots --no-lock
restic -r rclone:remote-primary:backups/node-primary snapshots --no-lock
restic -r rclone:remote-secondary:backrest_backup snapshots --no-lock
```

Use a writable temporary copy or a user that can create lock files if the
installed Restic rejects `--no-lock`. Never run write operations against a
repository being inspected.

Select the newest snapshot before the incident (for destructive changes, before
the change):

```bash
export RESTIC_REPOSITORY=/srv/backups/backrest_repo   # or a rclone: URI
export SNAP=<snapshot-id>
export REMOTE_REPOSITORY=<rclone:...>
export HEAVY_SNAP=<heavy-snapshot-id>
```

### 4. Restore host data

Restore into a staging directory first; never overwrite `/` blindly:

```bash
mkdir -p /restore
restic -r "$RESTIC_REPOSITORY" restore "$SNAP" \
  --target /restore --verify --no-lock
```

Snapshot paths are container paths (`/backup/...`, `/data/...`), not host paths.

1. Stop Docker: `systemctl stop docker`.
2. Restore `/opt` (excluding `/opt/stacks`, which is not in the snapshot):
   `rsync -aHAX /restore/backup/opt/ /opt/`.
3. Restore homelab working tree. `.git` is excluded, so clone the repository
   and overlay restored files:
   ```bash
   git clone git@github.com:example-org/homelab.git /home/user/homelab
   rsync -aHAX /restore/backup/homelab/ /home/user/homelab/
   chown -R deploy:deploy /home/user/homelab
   git -C /home/user/homelab status --short
   ```
   If GitHub is unreachable, restore the working tree and configure Git manually.
4. Restore Docker volumes:
   `rsync -aHAX /restore/backup/docker_volumes/ /var/lib/docker/volumes/`.
   Start Docker and verify `docker volume ls`. If Docker rejects restored
   `metadata.db`, create missing volumes with `docker volume create <name>` and
   restore only their `_data` directories.
5. Create excluded `backrest_data` volume and restore staging trees:
   ```bash
   docker volume create backrest_data
   rsync -aHAX /restore/data/dbdumps/ /var/lib/docker/volumes/backrest_data/_data/dbdumps/
   rsync -aHAX /restore/data/scripts/ /var/lib/docker/volumes/backrest_data/_data/scripts/
   rsync -aHAX /restore/data/stack-envs/ /var/lib/docker/volumes/backrest_data/_data/stack-envs/
   rsync -aHAX /restore/data/home-config/ /var/lib/docker/volumes/backrest_data/_data/home-config/
   rsync -aHAX /restore/data/host-config/ /var/lib/docker/volumes/backrest_data/_data/host-config/
   ```
6. Restore home configuration (selected paths only):
   ```bash
   install -d -m 0700 /home/user/.ssh /home/user/.gnupg
   rsync -aHAX /restore/data/home-config/.ssh/ /home/user/.ssh/
   rsync -aHAX /restore/data/home-config/.gnupg/ /home/user/.gnupg/
   rsync -aHAX /restore/data/home-config/.config/ /home/user/.config/
   rsync -aHAX /restore/data/home-config/bin/ /home/user/bin/
   for f in .gitconfig .bashrc .bash_aliases .profile .selected_editor; do
     cp -a "/restore/data/home-config/$f" "/home/user/$f"
   done
   cp -a /restore/data/home-config/alertmanager-telegram.local.yml /home/user/
   chown -R deploy:deploy /home/user/.ssh /home/user/.gnupg \
     /home/user/.config /home/user/bin /home/user/.gitconfig \
     /home/user/.bashrc /home/user/.bash_aliases /home/user/.profile \
     /home/user/.selected_editor
   chmod 600 /home/user/alertmanager-telegram.local.yml
   ```
   `rclone.conf` is not in the backup; copy it from the recovery kit only when
   needed.
7. Restore host configuration whitelist and reload systemd:
   ```bash
   rsync -aHAX /restore/data/host-config/ /etc/
   systemctl daemon-reload
   ```
   Verify staged files with `/restore/data/stack-envs/manifest.sha256`.
8. Restore `nextcloud_data` from HeavyData:
   ```bash
   restic -r "$REMOTE_REPOSITORY" restore "$HEAVY_SNAP" \
     --target /restore-heavy --include /backup/srv/nextcloud_data --verify --no-lock
   rsync -aHAX /restore-heavy/backup/srv/nextcloud_data/ /srv/nextcloud_data/
   chown -R www-data:www-data /srv/nextcloud_data
   ```

Ownership checks: Nextcloud data `www-data:www-data`; LinuxServer bind mounts
expect `PUID=1001`/`PGID=1001`; `/opt/core` and `/opt/compose` files are mostly
root-owned. The `/etc` whitelist includes systemd units, `sshd_config`, `fstab`,
`hosts`, `hostname`, timezone, sysctl, APT sources, cron, iptables and
`docker/daemon.json` when present; it excludes machine identity and SSH host
keys. Router/NAT, public DNS and the recovery kit remain manual steps.

### 5. Restore databases

Start only database services first using each stack's Compose file and `.env`.
Raw database volumes are excluded; start with an empty volume/bind and import the
logical dump.

AppFlowy PostgreSQL:

```bash
gunzip -c /restore/data/dbdumps/appflowy-postgres.sql.gz \
  | docker exec -i appflowy-postgres-1 sh -c 'psql -U "$POSTGRES_USER" -d postgres'
```

Nextcloud PostgreSQL:

```bash
docker exec -i nextcloud-db sh -c \
  'pg_restore -U "$POSTGRES_USER" -d "$POSTGRES_DB" \
   --clean --if-exists --no-owner --no-privileges' \
  < /restore/data/dbdumps/nextcloud-postgres.dump
```

Romm MariaDB:

```bash
gunzip -c /restore/data/dbdumps/romm-mariadb.sql.gz \
  | docker exec -i romm-db sh -c \
    'MYSQL_PWD="$MARIADB_ROOT_PASSWORD" mariadb -uroot'
```

Komodo MongoDB (also restores stack environments):

```bash
docker exec -i komodo-mongo mongorestore --archive --gzip --drop \
  < /restore/data/dbdumps/komodo-mongo.archive.gz
```

SQLite dumps to runtime paths:

| Dump | Runtime path |
| --- | --- |
| `sqlite/vaultwarden.sqlite` | `/opt/core/vaultwarden/vw-data/db.sqlite3` |
| `sqlite/npm.sqlite` | `/var/lib/docker/volumes/npm_data/_data/database.sqlite` |
| `sqlite/headscale.sqlite` | `/var/lib/docker/volumes/headscale_data/_data/db.sqlite` |
| `sqlite/homarr.sqlite` | `/opt/compose/homarr/appdata/db/db.sqlite` |
| `sqlite/sonarr.sqlite` | `/opt/compose/arr-stack/sonarr/config/sonarr.db` |
| `sqlite/prowlarr.sqlite` | `/opt/compose/arr-stack/prowlarr/config/prowlarr.db` |
| `sqlite/calibre.sqlite` | `/opt/compose/bookshelf/config/calibre-web/app.db` |
| `sqlite/grafana.sqlite` | `/var/lib/docker/volumes/monitoring-stack-gpnc_grafana-data/_data/grafana.db` |
| `sqlite/yamtrack.sqlite` | `/opt/compose/yamtrack/db/db.sqlite3` |

For Vaultwarden also restore `config.json`, `rsa_key.pem`, `attachments/`,
`sends/` and `icon_cache/` into `/opt/core/vaultwarden/vw-data/`. Verify each
SQLite file with `sqlite3 <file> 'PRAGMA integrity_check;'`.

### 6. Restore stack configuration and start stacks

1. Start `komodo` + `komodo-mongo` and confirm stack environment variables in
   Komodo. Deploying each stack recreates `/opt/stacks` and writes its `.env`.
2. If Komodo is unavailable, staged copies exist under
   `/var/lib/docker/volumes/backrest_data/_data/stack-envs/opt/stacks/`, with
   SHA-256 manifest.
3. Start stacks in [the startup order](#operations-and-ports).
4. Verify `backrest` and `backrest-exporter`: confirm three repositories and
   five plans, API user `prometheus` exists (recreate and update
   `BACKREST_EXPORTER_PASSWORD` if restored from older snapshot), run a manual
   Core backup, confirm Telegram `/backups` and `/verify`, and confirm
   `backrest-verify` next run.
5. Prometheus/Loki historical volumes are excluded; dashboards are provisioned
   from Git, so historical metrics and logs start empty.

### 7. Restore DNS, Cloudflare, VPN and edge node

- **Cloudflare/DDNS:** zone `example.com`; `cloudflare-ddns` updates the apex A
  record every 5 minutes using `CF_API_TOKEN` in `proxy-stack`. After the new
  host has a public IP, check `dig +short example.com` and subdomains. Recreate
  router port forwarding for 80/443 manually.
- **NPM/TLS:** `npm_data` and `npm_letsencrypt` restore proxy hosts and
  certificates. Verify green hosts in the admin UI; re-issue certificates if the
  public IP/DNS changed (HTTP-01 requires port 80 reachable).
- **AdGuard:** restore `adguard_conf` and `adguard_work`; verify admin UI and DNS
  rewrites; update DHCP/router DNS if host IP changed.
- **Headscale/Tailscale:** config in `/opt/core/headscale/config/config.yaml`,
  database in `headscale_data` plus `sqlite/headscale.sqlite`, Headplane config
  in `/opt/core/headscale/headplane-config/config.yaml`; Tailscale client state
  in `tailscale_data`. If state is rejected, create a pre-auth key and run
  `tailscale up` with the login server and hostname; verify `tailscale status`
  and Headplane.
- **Edge node:** confirm Tailscale client, Komodo periphery reconnection to the
  Komodo URL, remote Prometheus targets configured and UP, and cAdvisor/
  node-exporter metrics in Grafana.

### 8. Validation

- `docker ps` shows every expected container, none restarting; core stacks
  healthy.
- NPM admin/proxy hosts green; Grafana reachable, Prometheus targets UP, Loki
  receiving logs.
- Alertmanager reachable; Telegram `/status`, `/backups` and `/verify` respond.
- Vaultwarden login/decrypt; Nextcloud login/download; Romm, AppFlowy, Homarr,
  Bookshelf, *arr respond.
- Komodo UI shows all stacks and can deploy.
- AdGuard resolves internal names; Headscale shows edge node.
- Backrest UI shows repos/plans; manual Core backup succeeds; no missing-data
  alerts after first scrape.

### 9. Post-recovery

1. Rotate secrets potentially exposed: Restic password (`restic key passwd`),
   Telegram bot token, Cloudflare token, SSH keys, Komodo passkey if
   compromise is suspected.
2. Confirm `backrest-verify` next run and monthly schedule.
3. Update DNS TTLs and documentation; record measured RTO, deviations and gaps.

### Useful commands

```bash
restic -r "$REPO" snapshots --no-lock
restic -r "$REPO" ls "$SNAP" --no-lock | head
restic -r "$REPO" dump "$SNAP" /backup/opt/core/komodo/.env > /tmp/komodo.env
restic -r "$REPO" restore "$SNAP" --target /restore --verify --no-lock
restic -r "$REPO" check --read-data-subset=10% --no-lock
mkdir -p /mnt/restic
restic -r "$REPO" mount /mnt/restic --no-lock --allow-other
```

### Data map

| Host path | Snapshot path | Plan | Restore target |
| --- | --- | --- | --- |
| `/var/lib/docker/volumes` | `/backup/docker_volumes` | Core | `/var/lib/docker/volumes` |
| `/opt` (except `/opt/stacks` and bulk paths) | `/backup/opt` | Core | `/opt` |
| `/opt/minecraft_servers` | `/backup/opt/minecraft_servers` | HeavyData | `/opt/minecraft_servers` |
| AppFlowy MinIO volume | `/backup/docker_volumes/appflowy_minio_data` | HeavyData | same volume |
| Romm covers/resources | `/backup/opt/compose/romm/...` | Excluded | Reindex from `/mnt/media` |
| Nextcloud bundled code | `/backup/opt/compose/nextcloud/app_config/{apps,core,dist,3rdparty,lib,resources}` | Excluded | Provided by image |
| `/home/user/homelab` | `/backup/homelab` | Core | `/home/user/homelab` |
| Backrest dumps/scripts | `/data/dbdumps`, `/data/scripts` | Core | `backrest_data` volume |
| Staged stack envs | `/data/stack-envs` | Core | `backrest_data` volume |
| Staged home config | `/data/home-config` | Core | `/home/user` |
| Staged host config | `/data/host-config` | Core | `/etc` whitelist |
| Nextcloud files | `/backup/srv/nextcloud_data` | HeavyData | `/srv/nextcloud_data` |
| Yamtrack/Floppy image cache | `/backup/srv/appdata/yamtrack/image-cache` | ImageCache | `/srv/appdata/yamtrack/image-cache` |

### Performance notes

The local Restic repository may be on a slower portable USB disk. Core snapshots
are small (~0.7 GiB after excluding regenerable data), but HeavyData (Nextcloud,
Minecraft and AppFlowy) is several GiB and is I/O-bound by the source disk.
Scratch space on SSD speeds writes and verification, not source reads; prefer a
cloud repository restore when the local disk is the bottleneck.

## Related documentation

- [`controller/README.md`](controller/README.md) — controller and `drctl` deployment, API, commands, troubleshooting.
- [`bot/README.md`](bot/README.md) — unified Telegram bot commands and configuration.
- [`executor/README.md`](executor/README.md) — local executor installation and flow.
- [`handover/README.md`](handover/README.md) — control-plane handover procedure.
- [`images/README.md`](images/README.md) — local image export/load cache.
- [`config.example.yml`](config.example.yml) and [`nodes/node.example.yml`](nodes/node.example.yml) — configuration templates.
- [`../core/backrest/README.md`](../core/backrest/README.md) and [`../core/backrest/verify/README.md`](../core/backrest/verify/README.md) — backup verification and restore validation.
- [`../core/README.md`](../core/README.md) — core stack overview and startup order.
