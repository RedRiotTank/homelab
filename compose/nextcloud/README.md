# Nextcloud

A containerized and secure deployment of Nextcloud, utilizing PostgreSQL for the database and Redis for caching. The configuration is completely agnostic, with secrets and host-specific settings extracted to environment variables.

## Structure

- **`docker-compose.yml`**: The core, portable configuration for Nextcloud, PostgreSQL, and Redis.
- **`Dockerfile`**: Builds the Nextcloud image with `ffmpeg`/`ffprobe` for video previews.
- **`previews.config.php`**: Enables image and video (`OC\Preview\Movie`) preview providers; mounted into Nextcloud's `config/` directory.
- **`.env.example`**: Template for required environment variables.
- **`app_config/`**: Directory for Nextcloud's internal configuration (ignored by Git).
- **`db_data/`**: Directory for PostgreSQL database persistence (ignored by Git).

## Setup & Deployment

### 1. Configure Environment Variables
Copy the template file to create your local `.env`:

```bash
cp .env.example .env
nano .env
```

Ensure you set a strong `POSTGRES_PASSWORD`. The other variables (like the port or host paths) can be left as default unless you need to change them.

### 2\. Configure Local Monitoring (Optional)

If you are using a logging stack like Promtail/Loki, the `docker-compose.override.yml` file is versioned in Git and injects the monitoring network and labels:

```yaml
version: '3.8'
services:
  nextcloud-db:
    networks:
      - default
      - monitoring
    labels:
      logging_jobname: "nextcloud-logs"
      logging: "promtail"

  nextcloud:
    networks:
      - default
      - monitoring
    labels:
      logging_jobname: "nextcloud-logs"
      logging: "promtail"

networks:
  monitoring:
    external: true
```

### 3\. Build and Start

Once configured, deploy the stack:

```bash
docker compose up -d --build
```

When deploying through Komodo, enable **Run Build** for the stack so the custom
Nextcloud image (with `ffmpeg`) is rebuilt from the repository's `Dockerfile`.
If an older deployment already exists, redeploy the stack after pulling the
change and recreate the `nextcloud` container.

The service will be accessible locally at `http://127.0.0.1:8282` (or the port defined in your `.env` file).

### Video previews

Nextcloud ships with the `OC\Preview\Movie` provider disabled and does not
include `ffmpeg` in the upstream image. This stack builds a small image based on
`nextcloud:latest` that installs `ffmpeg` (which includes `ffprobe`), and mounts
`previews.config.php` read-only at
`/var/www/html/config/previews.config.php` to enable `OC\Preview\Movie` while
keeping the default image/text preview providers.

Existing videos get a thumbnail the next time the files view requests one. To
force preview generation for an existing folder, install the `previewgenerator`
app and run `occ preview:generate-all --path="/<user>/files/<folder>"`, or use
`occ preview:generate <file> <width> <height>` for a single file.

### End-to-end encryption (E2EE)

The server-side encryption app must remain disabled for E2EE. Install and enable
the client-side app with:

```bash
docker exec -u www-data nextcloud php occ app:install end_to_end_encryption
```

E2EE is intentionally client-side: user keys and the recovery mnemonic are
created and kept by the official desktop/mobile clients, and existing plaintext
folders cannot be converted to E2EE server-side. Each user must create an empty
encrypted folder from a client, move/copy their files into it through that
client, and verify the encrypted copies before removing the old plaintext
folder. Server-generated previews are not available for E2EE folders; clients
generate previews locally after decrypting. Old previews, trash, versions and
backups containing plaintext must be purged only after the migration has been
verified.

## Backups & Disaster Recovery

Back up the Nextcloud data directory, the database, and the application config.
Use database-consistent snapshots while the stack is running, or stop the
containers before copying files. [`core/backrest`](../../core/backrest/) is an
optional Restic-based example.

For recovery, restore the data directories before starting the containers
again.
