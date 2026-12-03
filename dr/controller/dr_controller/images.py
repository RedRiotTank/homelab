"""Local image manifest and `docker save`/`docker load` helpers."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import shlex
import subprocess
import tempfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .stage_runner import CommandRunner, LocalRunner


@dataclass
class ImageEntry:
    name: str
    image: str
    required_for: list[str] = field(default_factory=lambda: ["drill-core"])
    path: str = ""
    image_id: str = ""
    digest: str = ""
    sha256: str = ""
    size_bytes: int = 0
    exported_at: str = ""

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "ImageEntry":
        return cls(
            name=str(data["name"]),
            image=str(data["image"]),
            required_for=list(data.get("required_for") or ["drill-core"]),
            path=str(data.get("path", "")),
            image_id=str(data.get("image_id", "")),
            digest=str(data.get("digest", "")),
            sha256=str(data.get("sha256", "")),
            size_bytes=int(data.get("size_bytes", 0)),
            exported_at=str(data.get("exported_at", "")),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "image": self.image,
            "required_for": self.required_for,
            "path": self.path,
            "image_id": self.image_id,
            "digest": self.digest,
            "sha256": self.sha256,
            "size_bytes": self.size_bytes,
            "exported_at": self.exported_at,
        }


@dataclass
class ImageManifest:
    images: list[ImageEntry]
    api_version: str = "dr.homelab/v1"
    kind: str = "ImageManifest"

    @classmethod
    def from_file(cls, path: str) -> "ImageManifest":
        try:
            import yaml
        except ImportError as exc:  # pragma: no cover
            raise RuntimeError("PyYAML is required to read the image manifest") from exc
        with open(path, encoding="utf-8") as handle:
            data = yaml.safe_load(handle) or {}
        return cls(
            images=[ImageEntry.from_dict(item) for item in (data.get("images") or [])],
            api_version=str(data.get("apiVersion", "dr.homelab/v1")),
            kind=str(data.get("kind", "ImageManifest")),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "apiVersion": self.api_version,
            "kind": self.kind,
            "images": [entry.to_dict() for entry in self.images],
        }

    def save(self, path: str) -> None:
        try:
            import yaml
        except ImportError as exc:  # pragma: no cover
            raise RuntimeError("PyYAML is required to write the image manifest") from exc
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        payload = yaml.safe_dump(
            self.to_dict(), sort_keys=False, default_flow_style=False
        )
        tmp = target.with_suffix(target.suffix + ".tmp")
        tmp.write_text(payload, encoding="utf-8")
        os.replace(tmp, target)

    def required(self, profile: str) -> list[ImageEntry]:
        return [
            entry
            for entry in self.images
            if profile in entry.required_for or "all" in entry.required_for
        ]


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def export_images(
    manifest_path: str,
    cache_dir: str,
    *,
    profile: str = "drill-core",
    runner: CommandRunner | None = None,
    dry_run: bool = False,
    logger: logging.Logger | None = None,
) -> dict[str, Any]:
    """Export every local image required by a profile with `docker save`."""
    runner = runner or LocalRunner()
    logger = logger or logging.getLogger("dr-images")
    manifest = ImageManifest.from_file(manifest_path)
    selected = manifest.required(profile)
    if not selected:
        raise ValueError(f"no images in {manifest_path} require profile {profile!r}")

    cache = Path(cache_dir)
    cache.mkdir(parents=True, exist_ok=True)
    exported: list[dict[str, Any]] = []

    for entry in selected:
        out = cache / f"{entry.name}.tar"
        if dry_run:
            logger.info("dry-run: docker save -o %s %s", out, entry.image)
        else:
            inspect = runner.run(
                ["docker", "image", "inspect", entry.image, "--format", "{{.Id}}"],
                timeout=60,
            )
            if inspect.returncode != 0:
                raise RuntimeError(
                    f"image {entry.image} is not present locally: {inspect.stderr.strip()}"
                )
            image_id = inspect.stdout.strip().splitlines()[-1] if inspect.stdout else ""
            unchanged = (
                bool(entry.path)
                and Path(entry.path).exists()
                and entry.image_id == image_id
                and bool(entry.sha256)
                and entry.size_bytes == Path(entry.path).stat().st_size
            )
            if unchanged:
                logger.info("image %s unchanged; keeping %s", entry.image, entry.path)
            else:
                completed = runner.run(
                    ["docker", "save", "-o", str(out), entry.image], timeout=1800
                )
                if completed.returncode != 0:
                    raise RuntimeError(
                        f"docker save failed for {entry.image}: {completed.stderr.strip()}"
                    )
                entry.path = str(out)
                entry.image_id = image_id
                entry.sha256 = _sha256(out)
                entry.size_bytes = out.stat().st_size
                entry.exported_at = datetime.now(timezone.utc).isoformat()
                entry.digest = ""
        exported.append(
            {
                "name": entry.name,
                "image": entry.image,
                "path": entry.path,
                "sha256": entry.sha256,
                "size_bytes": entry.size_bytes,
            }
        )

    if not dry_run:
        manifest.save(manifest_path)
    return {"profile": profile, "images": exported, "dry_run": dry_run}


def load_images(
    manifest_path: str,
    *,
    profile: str = "drill-core",
    runner: CommandRunner | None = None,
    dry_run: bool = False,
    logger: logging.Logger | None = None,
) -> list[dict[str, Any]]:
    """Load exported images with `docker load`, verifying SHA-256 first."""
    runner = runner or LocalRunner()
    logger = logger or logging.getLogger("dr-images")
    manifest = ImageManifest.from_file(manifest_path)
    loaded: list[dict[str, Any]] = []
    for entry in manifest.required(profile):
        if not entry.path:
            raise RuntimeError(f"image {entry.name} has no exported path in manifest")
        path = Path(entry.path)
        if not path.exists():
            raise RuntimeError(f"exported image not found: {path}")
        actual = _sha256(path)
        if entry.sha256 and actual != entry.sha256:
            raise RuntimeError(f"checksum mismatch for {path}")
        if dry_run:
            logger.info("dry-run: docker load -i %s", path)
        else:
            completed = runner.run(["docker", "load", "-i", str(path)], timeout=1800)
            if completed.returncode != 0:
                raise RuntimeError(
                    f"docker load failed for {path}: {completed.stderr.strip()}"
                )
        loaded.append({"name": entry.name, "image": entry.image, "path": str(path)})
    return loaded
