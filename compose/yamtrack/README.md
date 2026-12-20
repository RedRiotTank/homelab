# Floppy (custom fork)

Floppy is the self-hosted media tracker (formerly Yamtrack) for movies, TV
shows, anime, manga, games, books, comics, and board games. This stack builds
the container image from the custom Floppy fork so the Floppy customizations
and physical ownership tracking features are included.

## Structure

- **`docker-compose.yml`**: Portable stack definition. Builds Floppy from
  `https://github.com/RedRiotTank/Floppy.git#dev` and runs Redis alongside it.
- **`docker-compose.override.yml`**: Attaches the services to the shared
  `proxy_net` and `monitoring_net` networks and adds Promtail logging labels.
- **`.env.example`**: Template for required environment variables.
- **`/opt/compose/yamtrack/db`**: Persistent SQLite database (outside Git).
- **`/opt/compose/yamtrack/redis`**: Persistent Redis data (outside Git).
- **`/srv/appdata/yamtrack/image-cache`**: Persistent cache for saved-library artwork (outside Git).

## Backups

The stack is covered by the Backrest stack in `core/backrest`:

- `/opt/compose/yamtrack/db` (SQLite database, uploaded covers and metadata)
  and `/opt/compose/yamtrack/redis` are included in the Core plans, and
  `dbdump.sh` also writes a consistent online SQLite dump to
  `/data/dbdumps/sqlite/yamtrack.sqlite`.
- `/srv/appdata/yamtrack/image-cache` is included in the weekly ImageCache plan.
- Compose definitions live in the homelab Git tree mounted as `/backup/homelab`.

## Deployment with Komodo

1. Add this directory as a Stack in Komodo, pointing to `compose/yamtrack` in
   the homelab repository.
2. Provide the environment variables from `.env.example` in the Stack
   environment (Komodo writes its own `.env`; do not commit a real `.env`).
3. Deploy the Stack. Komodo clones the homelab repository, and Docker Compose
   builds the custom image from the fork before starting the containers.

The app listens on port `8000` inside the container and is reached by Nginx
Proxy Manager over `proxy_net` as `http://yamtrack:8000`. No host port is
published.

`YAMTRACK_URLS` must match the public origin exactly (for example
`https://review.redriottank.com`) so Django accepts CSRF-protected requests
behind the reverse proxy.

## Manual deployment

```bash
cp .env.example .env
$EDITOR .env
docker compose up -d --build
```

Check logs with `docker compose logs -f yamtrack`.
