# Fiscus

Production-oriented Compose stack for [Fiscus](https://github.com/RedRiotTank/Fiscus)
(local development checkout: `/home/deployer/dev/Fiscus`). It is the real
service definition and is intentionally **not registered in Komodo yet** while
the application is still under development.

The public demo is a separate deployment mode; it lives outside this repository
under `/opt/compose/fiscus-demo` and is managed by Komodo as a Files on Host
stack, like the other services that stay outside the homelab GitOps repo.

## Layout

- `docker-compose.yml` — portable base definition. Builds the image from the
  Fiscus GitHub `main` branch, persists `/data`, and binds the dashboard to
  `127.0.0.1:8080`.
- `docker-compose.override.yml` — attaches the service to `proxy_net` and the
  `monitoring` network for Nginx Proxy Manager and Promtail.
- `.env.example` — configuration template based on the Fiscus repository.

## Deployment

```bash
cd compose/fiscus
cp .env.example .env
$EDITOR .env
docker compose up -d --build
```

Set at least `FISCUS_SERVER_USERNAME` and `FISCUS_SERVER_PASSWORD_HASH` before
exposing the dashboard through the reverse proxy. For Enable Banking, mount the
private key read-only and set `FISCUS_ENABLEBANKING_PRIVATE_KEY_PATH`.

Persistent state lives in the named volume `fiscus_data` (`/data`). Health
checks are exposed at `/healthz`, `/readyz`, and `/metrics`.
