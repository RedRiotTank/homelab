# Local Docker image cache

Images built locally cannot be pulled from a registry. This directory contains:

- `manifest.example.yml`: template committed to Git.
- `manifest.yml`: real manifest, outside Git (`/opt/dr/images/`).
- `cache/`: `docker save` tarballs, outside Git and backed up by Restic.

## Export

```bash
python3 dr/controller/drctl images export \
  --manifest /opt/dr/images/manifest.yml \
  --cache /opt/dr/images/cache \
  --profile drill-core
```

`drctl` records image ID, SHA-256 and size in the manifest atomically. Restic
encrypts the cache as part of the `/opt/dr` backup source.

## Load on a clean target

```bash
python3 dr/controller/drctl images load \
  --manifest /opt/dr/images/manifest.yml \
  --profile drill-core
```

The stage engine copies `/opt/dr/images/cache` to the target and loads every
tarball before starting the stacks. A checksum mismatch aborts the stage.
