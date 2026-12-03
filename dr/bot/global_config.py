"""Read the global N-node inventory used by the bot.

The bot does not assume a fixed two-node topology. It resolves the
Alertmanager/Prometheus/Backrest URLs from the node named in
``bot.endpoints_node`` and the local controller URL from
``bot.local_controller_url``.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml


DEFAULT_ENDPOINTS = {
    "alertmanager": "http://node-a:9093",
    "prometheus": "http://node-a:9090",
    "backrest_status": "http://node-a:9797/status",
    "backrest_verify": "http://node-a:9798/status",
    "dr_controller": "http://dr-controller:8787",
}


def load_global_config(path: str) -> dict[str, Any]:
    config_path = Path(path)
    if not config_path.exists():
        raise FileNotFoundError(f"global config not found: {config_path}")
    with config_path.open(encoding="utf-8") as handle:
        payload = yaml.safe_load(handle) or {}
    if not isinstance(payload, dict):
        raise ValueError(f"{config_path} must contain a YAML object")
    return payload


def resolve_bot_config(raw: dict[str, Any]) -> dict[str, str]:
    """Return the endpoint map for the bot and the local controller URL."""
    bot = raw.get("bot") or {}
    node_id = str(bot.get("endpoints_node") or "").strip()
    nodes = raw.get("nodes") or {}
    node = nodes.get(node_id) or {}
    endpoints = node.get("endpoints") or {}

    resolved = dict(DEFAULT_ENDPOINTS)
    for key, value in endpoints.items():
        if isinstance(value, str) and value.strip():
            resolved[key] = value.strip().rstrip("/")
    if not resolved.get("dr_controller"):
        resolved["dr_controller"] = DEFAULT_ENDPOINTS["dr_controller"]
    local_url = str(bot.get("local_controller_url") or "").strip()
    if local_url:
        resolved["dr_controller"] = local_url.rstrip("/")
    resolved["endpoints_node"] = node_id
    return resolved


def load_bot_config(path: str) -> dict[str, str]:
    return resolve_bot_config(load_global_config(path))
