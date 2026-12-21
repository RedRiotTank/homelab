# Homelab Stacks

A collection of self-hosted Docker Compose stacks, split into two layers:

- **`core/`** — infrastructure services: DNS, VPN, ingress, orchestration,
  observability, backups, and secrets.
- **`compose/`** — applications: media, books, dashboards, game servers, and
  other user-facing services.

Each stack is self-contained and follows the same shape:

```text
<stack>/
├── docker-compose.yml           # portable base definition
├── docker-compose.override.yml  # optional host-specific networks/labels
├── .env.example                 # configuration template
└── README.md                    # setup, operation, and verification
```

## Quick start

```bash
cd core/proxy-stack          # or any other stack
cp .env.example .env
$EDITOR .env                 # set paths, domains, ports, credentials
docker compose up -d
```

Some stacks depend on shared external Docker networks such as `proxy_net` and
`monitoring`. Create them first or deploy the stack that owns them.

## Repository layout

Each stack lives in its own directory:

```text
core/<stack>/      # infrastructure stacks
compose/<stack>/   # application stacks
```

A stack directory contains:

- `docker-compose.yml` — the portable base definition.
- `docker-compose.override.yml` — optional host-specific network and logging
  concerns.
- `.env.example` — a template for the variables the stack consumes.
- `README.md` — stack-specific setup and operational notes.

The repository itself can be cloned anywhere. Keep persistent data outside the
repository.

## Configuration

- Real `.env` files are ignored by Git. Only `.env.example` files are committed.
- Examples use placeholders such as `example.com`, `<your-host>`,
  `<your-domain>`, and `/path/to/...`. Replace them with values for your
  environment.
- Values in `.env.example` are templates: domains and URLs use `example.com` or
  `<your-domain>`, host paths use `/path/to/...` or a documented default,
  passwords/tokens/keys are placeholders, and optional integrations are
  disabled or left empty.
- Never commit secrets, private keys, real hostnames, internal IPs, or
  environment-specific configuration.
- Compose automatically loads `.env` from the project directory. Never commit
  it.

## Overrides

The base compose file should stay portable. Put host-specific concerns in
`docker-compose.override.yml`:

- Attaching a service to an external network such as `proxy_net` or
  `monitoring`.
- Adding logging labels.
- Binding ports to a loopback address.
- Mounting a certificate or host-specific configuration file.

If you do not use a shared monitoring stack, remove the `monitoring_net`
entries and logging labels from the override instead of deleting the whole
file.

## Resource limits

Every service in this repository defines a CPU limit and a memory limit. They
are **baseline caps, not reservations**: they protect the host from a runaway
container without preventing services from using spare capacity. Adjust them in
the stack's compose file for your hardware.

The defaults are intentionally conservative:

- Light services: `0.25–0.5` CPU and `128–512 MiB`.
- Medium applications and databases: `1–2` CPU and `1–2 GiB`.
- Jellyfin is deliberately higher (`6` CPU / `10 GiB`) because it is the primary
  media workload and indexing/transcoding can be heavy.

The Telegram bot's `/containers` command shows each container's live CPU and
memory against its limit. A warning marker appears if a limit is missing.

## Deployment models

The repository does not require a specific orchestrator. A stack can be
deployed with:

- Docker Compose directly on a host.
- Any GitOps or container-management platform (for example Komodo, Portainer,
  or a systemd unit).
- A multi-node setup: deploy the full `core/` stack on a primary node and the
  lightweight agents on edge nodes.

### Single host

Deploy the stacks you need with Docker Compose. Create shared external networks
first:

```bash
docker network create proxy_net
```

Then deploy the owning stacks (for example the reverse proxy and monitoring
stack) before the applications that attach to those networks.

### Orchestrator

Any orchestrator that can run Docker Compose or equivalent definitions can be
used. Point it at the stack directory, provide the environment values through
its secret/environment mechanism, and let it manage the lifecycle.

### Multi-node

A typical split is:

- **Primary node:** full infrastructure stack, including the reverse proxy,
  DNS/VPN control plane, monitoring hub, orchestration, and backups.
- **Edge node(s):** lightweight agents such as the VPN client, the
  orchestration agent, and the monitoring agent.

Connect nodes over a private network (VPN, WireGuard, Tailscale/Headscale, or a
private LAN). Remote scrape targets and node names are deployment data; keep
them in local, uncommitted files.

## Persistent data and backups

Persistent state should live outside the repository, either in named Docker
volumes or in host directories configured through `.env`. Choose a data-root
layout that fits your host, for example:

```text
<data-root>/<stack>/       # application or service state
<config-root>/<stack>/     # configuration that must not live in Git
```

Back those paths up with your preferred tool. `core/backrest/` is an optional
example based on Restic, including monthly restore verification. See
[`core/backrest/README.md`](core/backrest/README.md) and
[`core/backrest/verify/README.md`](core/backrest/verify/README.md).

## Monitoring

[`core/monitoring-stack-gpnc/`](core/monitoring-stack-gpnc/) is an optional
central Grafana/Prometheus/Loki/Alertmanager stack.
[`core/monitoring-agent-gpnc/`](core/monitoring-agent-gpnc/) is the optional
per-node agent for edge nodes.

- Keep central Prometheus/Loki data in persistent volumes or host paths.
- Remote target definitions are local, uncommitted files (by default under
  `core/monitoring-stack-gpnc/configs/prometheus/targets/*.yml`; set
  `PROMETHEUS_TARGETS_DIR` to use a directory outside the repository).
- Push logs from other stacks by adding the logging labels shown in their
  overrides; network membership alone is not required.

## Disaster recovery

The DR control plane, node profiles, handover, validation flows, and the
clean-host recovery runbook live in [`dr/README.md`](dr/README.md). The control
plane is N-node: [`dr/config.example.yml`](dr/config.example.yml) defines the
ordered candidates and [`dr/handover/`](dr/handover/) moves the controller and
bot between them. Destructive work is executed by the local `dr-executor`; the
scheduler only sends reminders and never starts a drill automatically. See
[`dr/controller/README.md`](dr/controller/README.md) for deployment and
secrets.

## Security checklist

- Do not commit `.env`, keys, certificates, tokens, or real infrastructure
  data.
- Bind management interfaces to loopback or a private network.
- Use a reverse proxy for TLS termination.
- Restrict orchestrator and monitoring endpoints to trusted networks.
- Review the `.env.example` of each stack before deploying it.

## License

Each stack keeps the license of its upstream project where applicable. See the
individual stack directories for details.
