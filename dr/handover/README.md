# Control-plane handover

Moves `dr-controller` and `dr-bot` between the candidates defined in
[`../config.example.yml`](../config.example.yml) without letting two processes
call `getUpdates` with the same Telegram token.

## Anti-collision rule

- The control plane runs on the healthy candidate with the **lowest `priority`**
  value.
- Before a drill, `ensure --target-node <node>` checks whether control is on the
  target node:
  - if not, it does nothing; if it detects an orphan poller on the target, it
    stops it as an anti-collision guard;
  - if control is on the target, it selects the next healthy candidate and
    performs handover.
- After rollback, `return-to-primary` returns control to the highest-priority
  available candidate.

## Handover sequence

1. Preventively stop any `dr-bot`/`dr-controller` that could be running on the
   receiver (anti-collision).
2. Take a consistent SQLite snapshot on the active node (`sqlite3.backup`).
3. Copy the snapshot and encrypted secrets to the receiver.
4. Run `docker compose --env-file /opt/dr/controller.env stop dr-bot dr-controller`
   on the source.
5. Install the database into the receiver's `dr_state` volume.
6. Run `docker compose up -d dr-controller dr-bot` on the receiver.
7. Verify `/healthz`; if it fails, stop the receiver and restart the source.

## Usage

From a candidate with the repo and PyYAML installed:

```bash
sudo apt-get install -y python3-yaml
# or: python3 -m pip install -r dr/handover/requirements.txt
# Without pip/sudo, the script can load PyYAML from /opt/dr/pylib.

cd /path/to/homelab

# Current status
python3 dr/handover/handover.py status

# Before simulating a drill of a candidate node
python3 dr/handover/handover.py ensure --target-node <node-id>

# After drill rollback
python3 dr/handover/handover.py return-to-primary

# Explicit handover
python3 dr/handover/handover.py handover --from <node-a> --to <node-b>

# Simulation without remote commands
python3 dr/handover/handover.py --dry-run ensure --target-node <node-id>
```

## Preparing a passive candidate

The initial deployment may use a **shared age identity** between candidates for
simplicity. Each node must have:

```bash
sudo install -d -m 700 /opt/dr/secrets
# Copy /opt/dr/secrets/age.key from the active node (0600) or use a separate
# age identity and re-encrypt secrets for both recipients.
```

Also ensure:

- Updated repo checkout at `/path/to/homelab`.
- `/opt/dr/controller.env` with that node's `DR_BIND_IP` and the same
  secrets/global-config paths.
- Built images:

  ```bash
  cd /path/to/homelab/dr/controller
  docker compose --env-file /opt/dr/controller.env build
  ```

- Containers prepared but stopped:

  ```bash
  docker compose --env-file /opt/dr/controller.env up -d
  docker compose --env-file /opt/dr/controller.env stop dr-bot dr-controller
  docker compose --env-file /opt/dr/controller.env ps
  ```

With `restart: unless-stopped`, a manually stopped container does not restart
after Docker restarts. Verify `dr-bot` is not active before proceeding.

## Requirements

- Passwordless SSH between candidates using keys configured in
  `control_plane.candidates[*].ssh.identity_file`.
- Docker and Docker Compose on both nodes.
- `dr-controller:local` image built on both nodes.
- Compose and encrypted secrets prepared on both nodes.
- `/opt/dr/config.yml` with the candidate list and health URLs.
- PyYAML on the host running the script.

## Integration with the drill plan

The drill workflow must call `ensure --target-node <node>` **before** freezing
the source and `return-to-primary` after rollback. Handover is an explicit step
in the DR runbook.

## Limitations

- Handover does not create nodes or provision secrets; it assumes each candidate
  already has the repo, Compose file, images and encrypted secrets.
- It does not sync reports or logs, only the state database and listed secrets.
- If the source is down, handover can only move control if a candidate has a
  valid database; it cannot recover lost state.
- If two controllers become active, Telegram returns `409`. `status` warns when
  more than one `/healthz` is active.
