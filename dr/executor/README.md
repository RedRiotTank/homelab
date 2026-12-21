# dr-executor — local executor

`dr-executor` runs on the host of the active control plane as the deployment
user under systemd. It is the process with permission to run `drctl
stage/shadow/cutover/rollback` and interact with Docker, libvirt and SSH. The
`dr-controller` container never mounts `docker.sock`.

## Flow

1. The controller creates a job in SQLite when an action is approved,
   scheduled, cut over or rolled back.
2. The executor claims the job through the local API `127.0.0.1:8788`.
3. It runs `drctl` against the real repository and writes logs under
   `/opt/dr/reports/executor/`.
4. It returns results/errors to the controller, which applies the state
   transition.
5. If the executor heartbeat is stale/offline, the controller refuses to advance.

## Installation template

```bash
install -m 600 dr/executor/dr-executor.env.example /opt/dr/executor.env
install -m 644 dr/executor/dr-executor.service.example \
  /etc/systemd/system/dr-executor.service
systemctl daemon-reload
systemctl enable --now dr-executor
```

Main variables:

```text
DR_REPO_DIR=/home/deployer/homelab
DR_CONTROLLER_URL=http://127.0.0.1:8788
DR_API_TOKEN_FILE=/opt/dr/secrets/dr-api.token.age
DR_AGE_IDENTITY_FILE=/opt/dr/secrets/age.key
DR_EXECUTOR_ID=<host>-executor
DR_EXECUTOR_LOG_DIR=/opt/dr/reports/executor
DR_EXECUTOR_LOCK=/opt/dr/state/executor.lock
```

The token is decrypted with `age`; if the host does not have the `age` binary,
the `dr-controller` container (which includes it) is used to decrypt it.
