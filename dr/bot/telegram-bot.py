#!/usr/bin/env python3
"""Telegram bot for homelab alerts and DR control.

Runs permanently on edge-node. The existing read-only Alertmanager
commands are kept, and the Phase 1 DR commands call the local dr-controller
API. The same bot token/chat ID are reused from the existing Alertmanager
configuration, optionally encrypted with age at rest.

Commands:
  /start, /help, /alerts, /silences, /status, /id, /backups, /verify,
  /containers, /dr <subcomando> (legacy /dr_* aliases remain accepted)
"""

from __future__ import annotations

import html
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

from global_config import load_bot_config

TELEGRAM_API = os.environ.get("TELEGRAM_API_URL", "https://api.telegram.org").rstrip("/")
ALERTMANAGER_URL = os.environ.get(
    "ALERTMANAGER_URL", "http://node-a:9093"
).rstrip("/")
PROMETHEUS_URL = os.environ.get(
    "PROMETHEUS_URL", "http://node-a:9090"
).rstrip("/")
BACKREST_STATUS_URL = os.environ.get(
    "BACKREST_STATUS_URL", "http://node-a:9797/status"
).rstrip("/")
BACKREST_VERIFY_STATUS_URL = os.environ.get(
    "BACKREST_VERIFY_STATUS_URL", "http://node-a:9798/status"
).rstrip("/")
CONFIG_FILE = os.environ.get(
    "TELEGRAM_CONFIG_FILE",
    os.environ.get("BOT_CONFIG_FILE", "/config/alertmanager.yml"),
)
ALLOWED_ENV = os.environ.get("TELEGRAM_ALLOWED_CHAT_IDS", "")
NODE_NAMES_ENV = os.environ.get("NODE_DISPLAY_NAMES", "")
POLL_TIMEOUT = int(os.environ.get("POLL_TIMEOUT", "50"))
DR_CONTROLLER_URL = os.environ.get(
    "DR_CONTROLLER_URL", "http://dr-controller:8787"
).rstrip("/")
DR_DEFAULT_NODE = os.environ.get("DR_DEFAULT_NODE", "node-primary")
DR_DEFAULT_PROFILE = os.environ.get("DR_DEFAULT_PROFILE", "drill-core")
DR_DEFAULT_TARGET = os.environ.get("DR_DEFAULT_TARGET", "crimson-kvm")
DR_AGE_IDENTITY_FILE = os.environ.get("DR_AGE_IDENTITY_FILE", "")
DR_ALLOWED_USER_IDS = {
    int(item.strip())
    for item in os.environ.get("DR_ALLOWED_USER_IDS", "").split(",")
    if item.strip()
}

# The N-node inventory is the source of truth for read-only endpoints. Env vars
# remain as a fallback for local testing and for older deployments.
GLOBAL_CONFIG_PATH = os.environ.get("DR_GLOBAL_CONFIG", "/opt/dr/config.yml")
try:
    _bot_endpoints = load_bot_config(GLOBAL_CONFIG_PATH)
except Exception as error:
    print(
        f"global config {GLOBAL_CONFIG_PATH} not loaded ({error}); "
        "using environment endpoint fallbacks",
        file=sys.stderr,
        flush=True,
    )
    _bot_endpoints = {}
if _bot_endpoints:
    ALERTMANAGER_URL = _bot_endpoints.get("alertmanager", ALERTMANAGER_URL).rstrip("/")
    PROMETHEUS_URL = _bot_endpoints.get("prometheus", PROMETHEUS_URL).rstrip("/")
    BACKREST_STATUS_URL = _bot_endpoints.get(
        "backrest_status", BACKREST_STATUS_URL
    ).rstrip("/")
    BACKREST_VERIFY_STATUS_URL = _bot_endpoints.get(
        "backrest_verify", BACKREST_VERIFY_STATUS_URL
    ).rstrip("/")
    DR_CONTROLLER_URL = _bot_endpoints.get(
        "dr_controller", DR_CONTROLLER_URL
    ).rstrip("/")

NODE_NAMES: dict[str, str] = {}
for item in (part.strip() for part in NODE_NAMES_ENV.split(",")):
    if ":" in item:
        key, value = item.split(":", 1)
        if key.strip() and value.strip():
            NODE_NAMES[key.strip()] = value.strip()


def log(message: str) -> None:
    print(message, flush=True)


def read_secret(path: str) -> str:
    """Read a plain file or decrypt a .age file with the age CLI."""
    if not path:
        return ""
    try:
        if path.endswith(".age"):
            if not DR_AGE_IDENTITY_FILE:
                raise RuntimeError("DR_AGE_IDENTITY_FILE is required for .age secrets")
            completed = subprocess.run(
                [
                    "age",
                    "--decrypt",
                    "--identity",
                    DR_AGE_IDENTITY_FILE,
                    path,
                ],
                check=False,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            if completed.returncode != 0:
                raise RuntimeError(completed.stderr.strip() or "age decrypt failed")
            return completed.stdout.strip()
        with open(path, encoding="utf-8") as handle:
            return handle.read().strip()
    except OSError as error:
        raise RuntimeError(f"cannot read {path}: {error}") from error


def read_telegram_settings() -> tuple[str, int]:
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    if not token:
        token = read_secret(os.environ.get("TELEGRAM_BOT_TOKEN_FILE", ""))
    chat_raw = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if token and chat_raw:
        return token, int(chat_raw)

    try:
        text = read_secret(CONFIG_FILE)
    except Exception as error:
        sys.exit(f"cannot read Telegram config {CONFIG_FILE}: {error}")

    token_match = re.search(r"bot_token:\s*'([^']+)'", text) or re.search(
        r'bot_token:\s*"([^"]+)"', text
    )
    chat_match = re.search(r"chat_id:\s*(-?\d+)", text)
    if not token_match or not chat_match:
        sys.exit(
            f"{CONFIG_FILE} does not define a Telegram bot_token and chat_id; "
            "provide TELEGRAM_CONFIG_FILE or TELEGRAM_BOT_TOKEN/CHAT_ID."
        )
    return token_match.group(1).strip(), int(chat_match.group(1))


TOKEN, DEFAULT_CHAT_ID = read_telegram_settings()
ALLOWED_CHATS = {
    int(item.strip()) for item in ALLOWED_ENV.split(",") if item.strip()
} or {DEFAULT_CHAT_ID}
DR_API_TOKEN = os.environ.get("DR_API_TOKEN", "").strip() or read_secret(
    os.environ.get("DR_API_TOKEN_FILE", "")
)


def telegram(method: str, params: dict, timeout: int = 65) -> dict:
    url = f"{TELEGRAM_API}/bot{TOKEN}/{method}"
    data = urllib.parse.urlencode(params).encode()
    request = urllib.request.Request(url, data=data)
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read().decode())


def alertmanager(path: str) -> object:
    request = urllib.request.Request(f"{ALERTMANAGER_URL}{path}")
    with urllib.request.urlopen(request, timeout=15) as response:
        return json.loads(response.read().decode())


def prometheus(query: str) -> list[dict]:
    url = f"{PROMETHEUS_URL}/api/v1/query?query={urllib.parse.quote(query)}"
    request = urllib.request.Request(url)
    with urllib.request.urlopen(request, timeout=15) as response:
        payload = json.loads(response.read().decode())
    return (payload.get("data") or {}).get("result") or []


def dr_api(method: str, path: str, payload: dict | None = None) -> dict:
    """Call the local dr-controller API."""
    headers = {"Accept": "application/json"}
    if DR_API_TOKEN:
        headers["Authorization"] = f"Bearer {DR_API_TOKEN}"
    data = None
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(
        f"{DR_CONTROLLER_URL}{path}",
        data=data,
        headers=headers,
        method=method.upper(),
    )
    last_error = None
    for attempt in range(2):
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                raw = response.read(2_000_000).decode("utf-8")
                return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as error:
            raw = error.read().decode("utf-8", errors="replace")
            try:
                detail = json.loads(raw).get("detail", raw)
            except json.JSONDecodeError:
                detail = raw
            raise RuntimeError(f"DR API {error.code}: {detail}") from error
        except (ConnectionError, TimeoutError, urllib.error.URLError) as error:
            last_error = error
            if attempt == 0:
                time.sleep(1)
                continue
            raise RuntimeError(f"DR API unavailable: {error}") from error
    raise RuntimeError(f"DR API unavailable: {last_error}")


def escape(value: object) -> str:
    return html.escape(str(value or ""))


def parse_time(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def human_duration(seconds: int) -> str:
    seconds = max(0, int(seconds))
    if seconds < 60:
        return "just now"
    minutes, seconds = divmod(seconds, 60)
    if minutes < 60:
        return f"{minutes}m"
    hours, minutes = divmod(minutes, 60)
    if hours < 24:
        return f"{hours}h {minutes}m"
    days, hours = divmod(hours, 24)
    return f"{days}d {hours}h"


def human_age(value: str | None) -> str:
    parsed = parse_time(value)
    if not parsed:
        return ""
    seconds = max(0, int((datetime.now(timezone.utc) - parsed).total_seconds()))
    return human_duration(seconds)


def human_age_epoch(value: int | float | None) -> str:
    if not value:
        return "never"
    return human_duration(int(time.time() - float(value)))


def human_time_epoch(value: int | float | None) -> str:
    if not value:
        return "—"
    return datetime.fromtimestamp(float(value)).astimezone().strftime("%Y-%m-%d %H:%M")


def human_bytes(value: int | float | None) -> str:
    size = float(value or 0)
    units = ("B", "KiB", "MiB", "GiB", "TiB")
    index = 0
    while size >= 1024 and index < len(units) - 1:
        size /= 1024
        index += 1
    return f"{size:.1f} {units[index]}" if index else f"{int(size)} B"


def human_time(value: str | None) -> str:
    parsed = parse_time(value)
    if not parsed:
        return "?"
    return parsed.astimezone().strftime("%Y-%m-%d %H:%M")


def severity_icon(severity: str) -> str:
    return {"critical": "🔴", "warning": "🟠", "info": "🔵"}.get(
        (severity or "").lower(), "⚪"
    )


def node_name(alert: dict) -> str:
    labels = alert.get("labels") or {}
    node = labels.get("node") or labels.get("instance") or "unknown"
    if ":" in node and not node.startswith("["):
        node = node.split(":", 1)[0]
    return NODE_NAMES.get(node, node)


def format_alert(alert: dict) -> str:
    labels = alert.get("labels") or {}
    annotations = alert.get("annotations") or {}
    severity = (labels.get("severity") or "").lower()
    icon = severity_icon(severity)
    line = f"{icon} <b>{escape(labels.get('alertname', 'alert'))}</b>"
    meta = []
    if severity:
        meta.append(f"<b>{escape(severity.upper())}</b>")
    for key, emoji in (
        ("device", "💾"),
        ("name", "📦"),
        ("job", "⚙️"),
    ):
        if labels.get(key):
            meta.append(f"{emoji} <code>{escape(labels[key])}</code>")
    if meta:
        line += " · " + " · ".join(meta)

    details = [line]
    if annotations.get("summary"):
        details.append(f"<i>{escape(annotations['summary'])}</i>")
    if annotations.get("description"):
        details.append(escape(annotations["description"]))
    started = human_age(alert.get("startsAt"))
    if started:
        details.append(f"🕒 {escape(started)}")
    return "\n".join(details)


def format_alerts(alerts: list[dict]) -> str:
    if not alerts:
        return "✅ <b>No active alerts</b>"
    groups: dict[str, list[dict]] = {}
    for alert in alerts:
        groups.setdefault(node_name(alert), []).append(alert)
    severity_rank = {"critical": 0, "warning": 1, "info": 2}
    blocks = [f"🔥 <b>{len(alerts)} active alert{'s' if len(alerts) != 1 else ''}</b>"]
    for node in sorted(groups, key=str.lower):
        blocks.append(f"🖥 <b>Node: {escape(node)}</b>")
        items = sorted(
            groups[node],
            key=lambda alert: (
                severity_rank.get(
                    ((alert.get("labels") or {}).get("severity") or "").lower(), 9
                ),
                (alert.get("labels") or {}).get("alertname", ""),
            ),
        )
        blocks.extend(format_alert(alert) for alert in items)
    return "\n\n".join(blocks)


def matcher_op(matcher: dict) -> str:
    is_regex = bool(matcher.get("isRegex"))
    is_equal = matcher.get("isEqual", True)
    if is_regex:
        return "=~" if is_equal else "!~"
    return "=" if is_equal else "!="


def format_silences(silences: list[dict]) -> str:
    active = [s for s in silences if (s.get("status") or {}).get("state") == "active"]
    if not active:
        return "🔕 <b>No active silences</b>"
    blocks = [f"🔕 <b>{len(active)} active silence{'s' if len(active) != 1 else ''}</b>"]
    for silence in active:
        labels = silence.get("matchers") or []
        matcher_text = ", ".join(
            f"{m.get('name')}{matcher_op(m)}{m.get('value')}" for m in labels
        )
        block = [
            f"🔇 <b>{escape(silence.get('createdBy', 'silence'))}</b>",
            f"<code>{escape(matcher_text)}</code>",
        ]
        if silence.get("comment"):
            block.append(f"<i>{escape(silence['comment'])}</i>")
        ends = human_time(silence.get("endsAt"))
        if ends != "?":
            block.append(f"⏳ ends {escape(ends)}")
        blocks.append("\n".join(block))
    return "\n\n".join(blocks)


def format_status() -> str:
    status = alertmanager("/api/v2/status")
    version = (status.get("versionInfo") or {}).get("version", "?")
    uptime = human_age(status.get("uptime")) or "?"
    cluster = (status.get("cluster") or {}).get("status", "?")
    return (
        "📊 <b>Alertmanager</b>\n"
        f"Version: <code>{escape(version)}</code>\n"
        f"Uptime: {escape(uptime)}\n"
        f"Cluster: {escape(cluster)}"
    )


def format_containers() -> str:
    def pmap(query: str) -> dict[tuple[str, str], float]:
        values: dict[tuple[str, str], float] = {}
        for item in prometheus(query):
            labels = item.get("metric") or {}
            name = labels.get("name")
            if not name:
                continue
            node = labels.get("node") or labels.get("instance") or "unknown"
            if ":" in node and not node.startswith("["):
                node = node.split(":", 1)[0]
            try:
                values[(node, name)] = float(item["value"][1])
            except (KeyError, IndexError, ValueError):
                continue
        return values

    memory = pmap("sum by (node,name) (container_memory_working_set_bytes{name=~\".+\"})")
    cpu = pmap("sum by (node,name) (rate(container_cpu_usage_seconds_total{name=~\".+\"}[5m]))")
    mem_limit = pmap("max by (node,name) (container_spec_memory_limit_bytes{name=~\".+\"})")
    cpu_limit = pmap(
        "max by (node,name) (container_spec_cpu_quota{name=~\".+\"} / container_spec_cpu_period{name=~\".+\"})"
    )

    keys = set(memory) | set(cpu) | set(mem_limit) | set(cpu_limit)
    if not keys:
        return "📦 <b>No container metrics found</b>"

    def fmt_bytes(value: float) -> str:
        if value >= 1024**3:
            return f"{value / 1024**3:.1f}G"
        return f"{value / 1024**2:.0f}M"

    def fmt_cpu(value: float) -> str:
        return f"{value:.2f}c"

    groups: dict[str, list[str]] = {}
    for node, name in keys:
        display = NODE_NAMES.get(node, node)
        mem = memory.get((node, name), 0.0)
        cpu_value = cpu.get((node, name), 0.0)
        mem_lim = mem_limit.get((node, name), 0.0)
        cpu_lim = cpu_limit.get((node, name), 0.0)
        if mem_lim <= 0 or mem_lim > 1e15:
            mem_lim = 0.0
        if cpu_lim <= 0 or cpu_lim > 1e6:
            cpu_lim = 0.0
        cpu_text = fmt_cpu(cpu_value) + (f"/{fmt_cpu(cpu_lim)}" if cpu_lim else "")
        mem_text = fmt_bytes(mem) + (f"/{fmt_bytes(mem_lim)}" if mem_lim else "")
        flag = "" if cpu_lim and mem_lim else " ⚠️"
        groups.setdefault(display, []).append(
            f"• <code>{escape(name)}</code> {cpu_text} {mem_text}{flag}"
        )

    blocks = [
        f"📦 <b>{len(keys)} containers</b>",
        "<i>cpu / memory; ⚠️ = missing limit</i>",
    ]
    for display in sorted(groups, key=str.lower):
        blocks.append(f"🖥 <b>Node: {escape(display)}</b> ({len(groups[display])})")
        blocks.extend(sorted(groups[display]))
    return "\n\n".join(blocks)


def fetch_backrest_status() -> dict:
    request = urllib.request.Request(BACKREST_STATUS_URL)
    with urllib.request.urlopen(request, timeout=15) as response:
        return json.loads(response.read().decode())


def format_backups(status: dict) -> str:
    if not status.get("up"):
        return (
            "💾 <b>Backrest</b> ❌\n"
            f"<i>{escape(status.get('error') or 'status unavailable')}</i>"
        )

    plans = status.get("plans") or []
    if not plans:
        return "💾 <b>Backrest</b>\nNo backup plans found."

    icons = {
        "success": "✅",
        "warning": "⚠️",
        "failed": "❌",
        "cancelled": "⏹",
        "unknown": "⚪",
    }

    def issues(plan: dict) -> list[str]:
        result = []
        if plan.get("stale"):
            result.append("⏳ stale")
        if plan.get("no_backup"):
            result.append("🚨 no successful backup")
        if plan.get("last_backup_failed"):
            result.append("❌ last backup failed")
        return result

    attention = sum(1 for plan in plans if issues(plan))
    repo_checks = {
        str(repo.get("id")): repo for repo in (status.get("repos") or [])
    }
    blocks = [
        "💾 <b>Backrest</b> ✅",
        f"<i>{len(plans)} plans · {attention} need attention</i>",
    ]
    groups: dict[str, list[dict]] = {}
    for plan in plans:
        groups.setdefault(plan.get("repo") or "unknown", []).append(plan)

    for repo in sorted(groups, key=str.lower):
        check = repo_checks.get(repo, {})
        check_time = check.get("last_check") or 0
        if check_time:
            check_icon = "❌" if check.get("last_check_failed") else "✅"
            check_text = (
                f"last check: {check_icon} "
                f"{human_age_epoch(check_time)}"
            )
        else:
            check_text = "last check: ⚪ never"
        blocks.append(
            f"📦 <b>Repo: {escape(repo)}</b>\n<i>{check_text}</i>"
        )
        for plan in sorted(groups[repo], key=lambda item: item.get("id", "")):
            status_name = plan.get("last_status") or "unknown"
            icon = icons.get(status_name, "⚪")
            flags = issues(plan)
            line = f"{icon} <b>{escape(plan.get('id'))}</b>"
            if flags:
                line += " · " + " · ".join(flags)
            last = (
                f"last success: {human_age_epoch(plan.get('last_success'))}"
                if plan.get("last_success")
                else "last success: never"
            )
            next_backup = plan.get("next_backup") or 0
            next_text = human_time_epoch(next_backup)
            if next_backup and next_backup < time.time():
                next_text += " ⚠️ overdue"
            blocks.append(
                f"{line}\n"
                f"{last} · last status: {escape(status_name)}\n"
                f"next: {escape(next_text)}\n"
                f"30d: {int(plan.get('success_30d', 0))} ok / "
                f"{int(plan.get('failed_30d', 0))} failed"
            )
    return "\n\n".join(blocks)


def fetch_backrest_verify_status() -> dict:
    request = urllib.request.Request(BACKREST_VERIFY_STATUS_URL)
    with urllib.request.urlopen(request, timeout=15) as response:
        return json.loads(response.read().decode())


def format_verify(status: dict) -> str:
    if not status.get("up"):
        return (
            "🧪 <b>Backup verification</b> ❌\n"
            f"<i>{escape(status.get('error') or 'status unavailable')}</i>"
        )

    result = str(status.get("result") or "never").lower()
    icons = {"pass": "✅", "fail": "❌", "never": "⚪"}
    icon = icons.get(result, "⚪")
    last_run = int(status.get("last_run") or 0)
    last_success = int(status.get("last_success") or 0)
    duration = int(status.get("duration_seconds") or 0)
    checks_total = int(status.get("checks_total") or 0)
    checks_failed = int(status.get("checks_failed") or 0)
    metrics = status.get("metrics") or {}
    restored_bytes = int(metrics.get("restored_bytes") or 0)
    restored_files = int(metrics.get("restored_files") or 0)
    next_run = int(status.get("next_run") or 0)
    now = time.time()

    if not last_run:
        blocks = [
            "🧪 <b>Backup verification</b> ⚪",
            "<i>No drill has run yet.</i>",
        ]
    else:
        duration_text = (
            human_duration(duration) if duration >= 60 else f"{duration}s"
        )
        blocks = [
            f"🧪 <b>Backup verification</b> {icon}\n"
            f"Last: <b>{escape(result.upper())}</b> · "
            f"{escape(human_time_epoch(last_run))} · {escape(duration_text)}"
        ]
        if last_success:
            blocks.append(
                f"Last success: {escape(human_age_epoch(last_success))} ago"
            )

    if status.get("repo"):
        blocks.append(
            f"Remote: <code>{escape(status['repo'])}</code> (rotation)"
        )
    if restored_bytes or restored_files:
        blocks.append(
            f"Restored: {escape(human_bytes(restored_bytes))} · "
            f"{restored_files:,} files"
        )
    if checks_total:
        blocks.append(
            f"Checks: {checks_total - checks_failed} passed · "
            f"{checks_failed} failed"
        )
    if next_run:
        next_text = human_time_epoch(next_run)
        if next_run <= now:
            next_text += " ⚠️ overdue"
        else:
            next_text += f" (in {human_duration(int(next_run - now))})"
        blocks.append(f"Next: {escape(next_text)}")

    snapshots = status.get("snapshots") or {}
    snapshot_lines = []
    for repo_id in sorted(snapshots):
        entries = snapshots.get(repo_id) or {}
        parts = []
        for kind in ("core", "heavy"):
            snapshot = entries.get(kind)
            if snapshot:
                parts.append(
                    f"{kind} <code>{escape(snapshot.get('short_id') or '?')}</code>"
                )
        if parts:
            snapshot_lines.append(
                f"• {escape(repo_id)}: " + ", ".join(parts)
            )
    if snapshot_lines:
        blocks.append("Snapshots:\n" + "\n".join(snapshot_lines[:4]))

    failures = [
        check
        for check in (status.get("checks") or [])
        if str(check.get("status") or "").lower() == "fail"
    ]
    if failures:
        blocks.append("❌ <b>Failed checks</b>")
        for check in failures[:3]:
            detail = check.get("detail") or ""
            line = f"• <code>{escape(check.get('name'))}</code>"
            if detail:
                line += f": <i>{escape(detail)}</i>"
            blocks.append(line)
    elif status.get("error"):
        blocks.append(f"<i>{escape(status['error'])}</i>")
    return "\n\n".join(blocks)


def keyboard() -> str:
    return json.dumps(
        {
            "inline_keyboard": [
                [
                    {"text": "🔥 Alerts", "callback_data": "alerts"},
                    {"text": "📦 Containers", "callback_data": "containers"},
                ],
                [
                    {"text": "💾 Backups", "callback_data": "backups"},
                    {"text": "🧪 Verify", "callback_data": "verify"},
                ],
                [
                    {"text": "🔕 Silences", "callback_data": "silences"},
                    {"text": "📊 Status", "callback_data": "status"},
                ],
                [
                    {"text": "🧪 DR status", "callback_data": "dr_status"},
                    {"text": "🗓 Plan DR", "callback_data": f"dr_plan:{DR_DEFAULT_NODE}"},
                ],
                [
                    {"text": "🔄 Refresh alerts", "callback_data": "alerts"},
                ],
            ]
        }
    )


def send(
    chat_id: int,
    text: str,
    with_keyboard: bool = True,
    reply_markup: str | None = None,
) -> None:
    limit = 3900
    chunks: list[str] = []
    current = ""
    for line in text.splitlines():
        while len(line) > limit:
            if current:
                chunks.append(current)
                current = ""
            chunks.append(line[:limit])
            line = line[limit:]
        if len(current) + len(line) + 1 > limit:
            if current:
                chunks.append(current)
            current = line
        else:
            current = line if not current else current + "\n" + line
    if current:
        chunks.append(current)
    if not chunks:
        chunks = [""]

    for index, chunk in enumerate(chunks):
        params = {
            "chat_id": chat_id,
            "text": chunk,
            "parse_mode": "HTML",
            "disable_web_page_preview": "true",
        }
        if index == len(chunks) - 1:
            if reply_markup is not None:
                params["reply_markup"] = reply_markup
            elif with_keyboard:
                params["reply_markup"] = keyboard()
        telegram("sendMessage", params)


def is_allowed(chat_id: int) -> bool:
    return chat_id in ALLOWED_CHATS


def fetch_alerts() -> list[dict]:
    return alertmanager("/api/v2/alerts?active=true&silenced=false&inhibited=false")


def fetch_silences() -> list[dict]:
    return alertmanager("/api/v2/silences")


def format_dr_status(data: dict) -> str:
    state = str(data.get("state") or "unknown")
    icon = {
        "idle": "🟢",
        "due_soon": "🟠",
        "overdue": "🔴",
        "snoozed": "😴",
        "awaiting_approval": "⏳",
        "approved": "✅",
        "staging": "🧱",
        "staged": "🟡",
        "shadow_starting": "🧪",
        "awaiting_shadow_validation": "🧪",
        "shadow_cleaning": "🧹",
        "cutting_over": "✂️",
        "awaiting_router": "🛣️",
        "verifying_ingress": "🔎",
        "awaiting_validation": "🧪",
        "rolling_back": "↩️",
        "awaiting_router_back": "🛣️",
        "verifying_source": "🔎",
        "completed": "🏁",
        "failed": "❌",
        "failed_safe": "🚨",
        "recovering": "🚨",
        "recovered": "✅",
    }.get(state, "⚪")
    lines = [
        f"{icon} <b>DR status</b>: {escape(state.replace('_', ' ').upper())}",
        f"Last success: <b>{escape(data.get('last_successful_drill_at_display') or 'never')}</b>",
        f"Next due: <b>{escape(data.get('next_due_at_display') or 'unknown')}</b>",
    ]
    days = int(data.get("days_until", 0))
    if days < 0:
        lines.append(f"Overdue by <b>{abs(days)}</b> day(s).")
    elif days == 0:
        lines.append("Due <b>today</b>.")
    else:
        lines.append(f"Days remaining: <b>{days}</b>.")
    if data.get("snoozed_until"):
        lines.append(f"Snoozed until: {escape(data['snoozed_until'])}")
    active = data.get("active_drill")
    if active:
        lines.append(
            f"Active drill: <code>{escape(active.get('id'))}</code> "
            f"({escape(active.get('node'))}, {escape(active.get('profile'))}, "
            f"{escape(active.get('status'))})"
        )
    lines.append(
        "\n<i>Shadow DR valida en paralelo sin detener RedServer. "
        "Ningún drill empieza solo; cutover/recover exigen confirmación tipada.</i>"
    )
    return "\n".join(lines)


def format_dr_plan(payload: dict) -> str:
    drill = payload.get("drill") or payload
    return (
        "🗓 <b>DR plan created</b>\n"
        f"ID: <code>{escape(drill.get('id'))}</code>\n"
        f"Node: <b>{escape(drill.get('node'))}</b>\n"
        f"Profile: <b>{escape(drill.get('profile'))}</b>\n"
        f"Target: <b>{escape(drill.get('target'))}</b>\n"
        f"Status: <b>{escape(drill.get('status'))}</b>\n\n"
        f"Para aprobar y lanzar staging, escribe:\n"
        f"<code>/dr approve {escape(drill.get('id'))} {escape(drill.get('node'))}</code>\n\n"
        "<i>La aprobación ejecuta staging aislado. Después podrás elegir "
        "<code>/dr shadow &lt;id&gt; SHADOW</code> (paralelo, sin parar RedServer) "
        "o <code>/dr cutover &lt;id&gt; CUTOVER</code> (corte completo).</i>"
    )


def format_dr_history(payload: dict) -> str:
    drills = payload.get("drills") or []
    if not drills:
        return "📭 No DR plans recorded."
    lines = ["🗂 <b>DR history</b>"]
    for drill in drills[:10]:
        lines.append(
            f"• <code>{escape(drill.get('id'))}</code> · "
            f"{escape(drill.get('node'))} · {escape(drill.get('profile'))} · "
            f"<b>{escape(drill.get('status'))}</b>"
        )
    return "\n".join(lines)


DR_SUBCOMMANDS = frozenset(
    {
        "help",
        "status",
        "plan",
        "approve",
        "logs",
        "check",
        "pass",
        "fail",
        "cutover",
        "router",
        "abort",
        "shadow",
        "recover",
        "cancel",
        "snooze",
        "history",
        "complete",
    }
)
DR_LEGACY_COMMANDS = {
    "/dr_help": "help",
    "/dr_status": "status",
    "/dr_plan": "plan",
    "/dr_approve": "approve",
    "/dr_logs": "logs",
    "/dr_check": "check",
    "/dr_pass": "pass",
    "/dr_fail": "fail",
    "/dr_cutover": "cutover",
    "/dr_router": "router",
    "/dr_abort": "abort",
    "/dr_shadow": "shadow",
    "/dr_recover": "recover",
    "/dr_cancel": "cancel",
    "/dr_snooze": "snooze",
    "/dr_history": "history",
    "/dr_complete": "complete",
}


def parse_dr_command(
    command: str, args: list[str] | None = None
) -> tuple[str, list[str]] | None:
    """Normalize ``/dr <sub>`` and legacy ``/dr_*`` commands."""
    normalized = (command or "").split("@", 1)[0].strip().lower()
    rest = [str(item) for item in (args or [])]
    if normalized == "/dr":
        if not rest:
            return "help", []
        sub = rest[0].strip().lower()
        if sub in DR_SUBCOMMANDS:
            return sub, rest[1:]
        return "unknown", rest
    legacy = DR_LEGACY_COMMANDS.get(normalized)
    if legacy:
        return legacy, rest
    return None


def dr_help_keyboard() -> str:
    return json.dumps(
        {
            "inline_keyboard": [
                [
                    {"text": "📊 DR status", "callback_data": "dr_status"},
                    {
                        "text": "🗓 Plan DR",
                        "callback_data": f"dr_plan:{DR_DEFAULT_NODE}",
                    },
                ],
                [
                    {"text": "🗂 Historial", "callback_data": "dr_history"},
                    {"text": "😴 Snooze 7d", "callback_data": "dr_snooze:7"},
                ],
                [
                    {"text": "🔥 Alerts", "callback_data": "alerts"},
                    {"text": "💾 Backups", "callback_data": "backups"},
                ],
            ]
        }
    )


def dr_help_text() -> str:
    return (
        "🧪 <b>DR commands</b>\n\n"
        "/dr — esta ayuda con botones\n"
        "/dr status — estado y cuenta atrás\n"
        "/dr plan [node] [profile] [target] — crear plan\n"
        "/dr approve &lt;id&gt; &lt;node&gt; — aprobar y lanzar staging\n"
        "/dr shadow &lt;id&gt; SHADOW — validar en paralelo (sin parar RedServer)\n"
        "/dr cutover &lt;id&gt; CUTOVER — corte completo\n"
        "/dr router &lt;id&gt; TARGET|SOURCE — confirmar DNAT manual\n"
        "/dr check &lt;id&gt; &lt;service&gt; [pass|fail] [nota] — checklist\n"
        "/dr pass &lt;id&gt; PASS — validación completa\n"
        "/dr fail &lt;id&gt; FAIL — fallo; cleanup shadow o rollback\n"
        "/dr abort &lt;id&gt; — abortar y limpiar/revertir\n"
        "/dr recover &lt;id&gt; RECOVER [motivo] — catástrofe real\n"
        "/dr logs &lt;id&gt; — eventos del drill\n"
        "/dr cancel &lt;id&gt; — cancelar plan pendiente\n"
        "/dr snooze [days] — silenciar recordatorios\n"
        "/dr history — planes recientes\n"
        "/dr complete &lt;id&gt; &lt;node&gt; pass|fail — resultado manual\n\n"
        "<i>Shadow DR nunca para RedServer ni toca Tailscale/router. "
        "El cutover completo sigue siendo una acción separada.</i>"
    )


def _dr_cleanup_message(prefix: str, drill: dict) -> str:
    status = str(drill.get("status") or "")
    if status == "SHADOW_CLEANING":
        return (
            f"{prefix} Cleanup shadow iniciado; "
            "RedServer permanece online y se retiran DNS/alias dr-*."
        )
    return f"{prefix} Iniciando rollback/cleanup."


def handle_dr_command(
    chat_id: int,
    command: str,
    args: list[str],
    user_id: int | None,
) -> bool:
    parsed = parse_dr_command(command, args)
    if parsed is None:
        return False
    subcommand, args = parsed
    if not DR_ALLOWED_USER_IDS or user_id not in DR_ALLOWED_USER_IDS:
        send(
            chat_id,
            "❌ Your Telegram user is not authorized for DR actions.",
            with_keyboard=False,
        )
        return True

    try:
        if subcommand == "help":
            send(
                chat_id,
                dr_help_text(),
                reply_markup=dr_help_keyboard(),
            )
            return True
        if subcommand == "unknown":
            send(
                chat_id,
                "❌ Subcomando DR no reconocido. Usa /dr para ver la ayuda.",
                with_keyboard=False,
            )
            return True
        if subcommand == "status":
            send(chat_id, format_dr_status(dr_api("GET", "/api/v1/status")))
            return True
        if subcommand == "plan":
            node = args[0] if args else DR_DEFAULT_NODE
            profile = args[1] if len(args) > 1 else DR_DEFAULT_PROFILE
            target = args[2] if len(args) > 2 else DR_DEFAULT_TARGET
            payload = dr_api(
                "POST",
                "/api/v1/drills",
                {
                    "node": node,
                    "profile": profile,
                    "target": target,
                    "requested_by": user_id,
                },
            )
            send(chat_id, format_dr_plan(payload))
            return True
        if subcommand == "approve":
            if len(args) < 2:
                send(chat_id, "Usage: /dr approve <id> <node>", with_keyboard=False)
                return True
            payload = dr_api(
                "POST",
                f"/api/v1/drills/{args[0]}/approve",
                {"user_id": user_id, "confirm": args[1]},
            )
            drill = payload.get("drill") or payload
            send(
                chat_id,
                f"⏳ Staging encolado para <code>{escape(drill.get('id'))}</code>.\n"
                "Cuando termine podrás usar <code>/dr shadow &lt;id&gt; SHADOW</code> "
                "o <code>/dr cutover &lt;id&gt; CUTOVER</code>.",
            )
            return True
        if subcommand == "shadow":
            if len(args) < 2:
                send(chat_id, "Usage: /dr shadow <id> SHADOW", with_keyboard=False)
                return True
            payload = dr_api(
                "POST",
                f"/api/v1/drills/{args[0]}/shadow",
                {"user_id": user_id, "confirm": args[1]},
            )
            drill = payload.get("drill") or payload
            send(
                chat_id,
                f"🧪 Shadow DR iniciado para <code>{escape(drill.get('id'))}</code>.\n"
                "RedServer sigue online; sin Tailscale target ni cambio de router/DNAT.",
            )
            return True
        if subcommand == "cutover":
            if len(args) < 2:
                send(chat_id, "Usage: /dr cutover <id> CUTOVER", with_keyboard=False)
                return True
            payload = dr_api(
                "POST",
                f"/api/v1/drills/{args[0]}/cutover",
                {"user_id": user_id, "confirm": args[1]},
            )
            drill = payload.get("drill") or payload
            send(
                chat_id,
                f"✂️ Cutover iniciado para <code>{escape(drill.get('id'))}</code>.",
            )
            return True
        if subcommand == "router":
            if len(args) < 2:
                send(
                    chat_id,
                    "Usage: /dr router <id> TARGET|SOURCE",
                    with_keyboard=False,
                )
                return True
            payload = dr_api(
                "POST",
                f"/api/v1/drills/{args[0]}/router",
                {"user_id": user_id, "direction": args[1]},
            )
            drill = payload.get("drill") or payload
            send(
                chat_id,
                f"🛣️ Confirmación DNAT registrada: <b>{escape(args[1].upper())}</b>.",
            )
            return True
        if subcommand == "check":
            if len(args) < 2:
                send(
                    chat_id,
                    "Usage: /dr check <id> <service> [pass|fail] [nota]",
                    with_keyboard=False,
                )
                return True
            result = "pass"
            note = ""
            if len(args) >= 3 and args[2].lower() in ("pass", "fail"):
                result = args[2].lower()
                note = " ".join(args[3:]) if len(args) > 3 else ""
            elif len(args) > 2:
                note = " ".join(args[2:])
            payload = dr_api(
                "POST",
                f"/api/v1/drills/{args[0]}/check",
                {
                    "user_id": user_id,
                    "service": args[1],
                    "result": result,
                    "note": note,
                },
            )
            check = payload.get("check") or payload
            send(
                chat_id,
                f"🧪 <b>{escape(check.get('service'))}</b>: "
                f"<b>{escape(check.get('status'))}</b>",
            )
            return True
        if subcommand == "pass":
            if len(args) < 2:
                send(chat_id, "Usage: /dr pass <id> PASS", with_keyboard=False)
                return True
            payload = dr_api(
                "POST",
                f"/api/v1/drills/{args[0]}/pass",
                {"user_id": user_id, "confirm": args[1]},
            )
            drill = payload.get("drill") or payload
            send(chat_id, "✅ " + _dr_cleanup_message("Pass registrado.", drill))
            return True
        if subcommand == "fail":
            if len(args) < 1:
                send(chat_id, "Usage: /dr fail <id> FAIL", with_keyboard=False)
                return True
            reason = " ".join(args[1:]) if len(args) > 1 else "FAIL"
            payload = dr_api(
                "POST",
                f"/api/v1/drills/{args[0]}/fail",
                {"user_id": user_id, "reason": reason},
            )
            drill = payload.get("drill") or payload
            send(chat_id, "❌ " + _dr_cleanup_message("Fail registrado.", drill))
            return True
        if subcommand == "abort":
            if not args:
                send(chat_id, "Usage: /dr abort <id>", with_keyboard=False)
                return True
            payload = dr_api(
                "POST",
                f"/api/v1/drills/{args[0]}/abort",
                {"user_id": user_id, "reason": "operator abort"},
            )
            drill = payload.get("drill") or payload
            send(chat_id, "🛑 " + _dr_cleanup_message("Abort registrado.", drill))
            return True
        if subcommand == "recover":
            if len(args) < 2:
                send(
                    chat_id,
                    "Usage: /dr recover <id> RECOVER [motivo]",
                    with_keyboard=False,
                )
                return True
            reason = " ".join(args[2:]) if len(args) > 2 else "declared disaster"
            payload = dr_api(
                "POST",
                f"/api/v1/drills/{args[0]}/recover",
                {"user_id": user_id, "confirm": args[1], "reason": reason},
            )
            send(chat_id, "🚨 Modo RECOVER activado. El target queda como producción.")
            return True
        if subcommand == "logs":
            if not args:
                send(chat_id, "Usage: /dr logs <id>", with_keyboard=False)
                return True
            payload = dr_api("GET", f"/api/v1/drills/{args[0]}")
            events = payload.get("events") or []
            lines = [f"📜 <b>Eventos</b> <code>{escape(args[0])}</code>"]
            for event in events[:12]:
                lines.append(
                    f"• {escape(event.get('created_at'))} · "
                    f"<b>{escape(event.get('kind'))}</b>: "
                    f"{escape(event.get('message'))}"
                )
            send(chat_id, "\n".join(lines) if len(lines) > 1 else "Sin eventos.")
            return True
        if subcommand == "complete":
            if len(args) < 3:
                send(
                    chat_id,
                    "Usage: /dr complete <id> <node> pass|fail",
                    with_keyboard=False,
                )
                return True
            payload = dr_api(
                "POST",
                f"/api/v1/drills/{args[0]}/complete",
                {
                    "user_id": user_id,
                    "confirm": args[1],
                    "result": args[2],
                },
            )
            drill = payload.get("drill") or payload
            send(
                chat_id,
                f"📝 Result recorded for <code>{escape(drill.get('id'))}</code>: "
                f"<b>{escape(drill.get('result'))}</b>.",
            )
            return True
        if subcommand == "cancel":
            if not args:
                send(chat_id, "Usage: /dr cancel <id>", with_keyboard=False)
                return True
            payload = dr_api(
                "POST",
                f"/api/v1/drills/{args[0]}/cancel",
                {"user_id": user_id},
            )
            drill = payload.get("drill") or payload
            send(
                chat_id,
                f"🛑 Plan <code>{escape(drill.get('id'))}</code> cancelled.",
            )
            return True
        if subcommand == "snooze":
            days = None
            if args:
                try:
                    days = int(args[0])
                except ValueError:
                    send(chat_id, "Usage: /dr snooze [days 1-90]")
                    return True
            payload = dr_api(
                "POST",
                "/api/v1/snooze",
                {"user_id": user_id, "days": days},
            )
            send(
                chat_id,
                f"😴 Reminders snoozed for {payload.get('days')} day(s) "
                f"until {escape(payload.get('snoozed_until'))}.",
            )
            return True
        if subcommand == "history":
            send(chat_id, format_dr_history(dr_api("GET", "/api/v1/drills")))
            return True
    except Exception as error:
        send(chat_id, f"❌ DR command failed: {escape(error)}", with_keyboard=False)
        return True
    send(chat_id, "Use /dr to see DR commands.", with_keyboard=False)
    return True


def handle_command(chat_id: int, text: str, user_id: int | None = None) -> None:
    parts = text.split()
    command = parts[0].split("@", 1)[0].lower()
    args = parts[1:]
    if command == "/id":
        send(chat_id, f"🆔 <code>{chat_id}</code>", with_keyboard=False)
        return
    if not is_allowed(chat_id):
        log(f"ignored command from unauthorized chat {chat_id}")
        return
    if command in ("/start", "/help"):
        send(
            chat_id,
            "🤖 <b>Homelab alerts + DR</b>\n"
            "I can show Alertmanager state and manage the DR plan lifecycle.\n\n"
            "🔥 /alerts — active alerts\n"
            "📦 /containers — all containers and limits\n"
            "💾 /backups — Backrest plan status\n"
            "🧪 /verify — monthly restore drill result\n"
            "🔕 /silences — active silences\n"
            "📊 /status — Alertmanager version and uptime\n"
            "🆔 /id — this chat ID\n\n"
            "🧪 <b>DR</b>\n"
            "/dr — ayuda DR y botones\n"
            "/dr status — countdown and current state\n"
            "/dr plan [node] [profile] [target] — create a plan (no execution)\n"
            "/dr approve &lt;id&gt; &lt;node&gt; — aprobar y lanzar staging\n"
            "/dr shadow &lt;id&gt; SHADOW — validar en paralelo sin parar RedServer\n"
            "/dr cutover &lt;id&gt; CUTOVER — corte completo\n"
            "/dr router &lt;id&gt; TARGET|SOURCE — confirmar DNAT manual\n"
            "/dr check &lt;id&gt; &lt;svc&gt; [pass|fail] — checklist\n"
            "/dr pass &lt;id&gt; PASS — validación completa\n"
            "/dr fail &lt;id&gt; FAIL — fallo y cleanup/rollback\n"
            "/dr abort &lt;id&gt; — abortar y limpiar/revertir\n"
            "/dr recover &lt;id&gt; RECOVER motivo — catástrofe real\n"
            "/dr logs &lt;id&gt; — eventos del drill\n"
            "/dr cancel &lt;id&gt; — cancelar plan pendiente\n"
            "/dr snooze [days] — snooze reminders\n"
            "/dr history — recent DR plans\n\n"
            "<i>Ningún drill empieza solo. Shadow no detiene RedServer; "
            "cutover/recover exigen confirmación tipada.</i>",
        )
    elif handle_dr_command(chat_id, command, args, user_id):
        return
    elif command == "/alerts":
        try:
            send(chat_id, format_alerts(fetch_alerts()))
        except Exception as error:
            send(chat_id, f"❌ Could not read alerts: {escape(error)}")
    elif command == "/containers":
        try:
            send(chat_id, format_containers())
        except Exception as error:
            send(chat_id, f"❌ Could not read containers: {escape(error)}")
    elif command == "/backups":
        try:
            send(chat_id, format_backups(fetch_backrest_status()))
        except Exception as error:
            send(chat_id, f"❌ Could not read backups: {escape(error)}")
    elif command == "/verify":
        try:
            send(chat_id, format_verify(fetch_backrest_verify_status()))
        except Exception as error:
            send(chat_id, f"❌ Could not read verification: {escape(error)}")
    elif command == "/silences":
        try:
            send(chat_id, format_silences(fetch_silences()))
        except Exception as error:
            send(chat_id, f"❌ Could not read silences: {escape(error)}")
    elif command == "/status":
        try:
            send(chat_id, format_status())
        except Exception as error:
            send(chat_id, f"❌ Could not read status: {escape(error)}")
    else:
        send(chat_id, "Use /help to see the available commands.")


def handle_callback(callback: dict) -> None:
    chat_id = ((callback.get("message") or {}).get("chat") or {}).get("id")
    if chat_id is None:
        return
    user_id = (callback.get("from") or {}).get("id")
    telegram("answerCallbackQuery", {"callback_query_id": callback["id"]})
    if not is_allowed(chat_id):
        log(f"ignored callback from unauthorized chat {chat_id}")
        return
    data = callback.get("data")
    if data == "alerts":
        send(chat_id, format_alerts(fetch_alerts()))
    elif data == "containers":
        send(chat_id, format_containers())
    elif data == "backups":
        send(chat_id, format_backups(fetch_backrest_status()))
    elif data == "verify":
        try:
            send(chat_id, format_verify(fetch_backrest_verify_status()))
        except Exception as error:
            send(chat_id, f"❌ Could not read verification: {escape(error)}")
    elif data == "silences":
        send(chat_id, format_silences(fetch_silences()))
    elif data == "status":
        send(chat_id, format_status())
    elif data == "dr_status":
        handle_dr_command(chat_id, "/dr", ["status"], user_id)
    elif data == "dr_history":
        handle_dr_command(chat_id, "/dr", ["history"], user_id)
    elif data == "dr_help":
        handle_dr_command(chat_id, "/dr", [], user_id)
    elif isinstance(data, str) and data.startswith("dr_plan:"):
        handle_dr_command(
            chat_id, "/dr", ["plan", data.split(":", 1)[1]], user_id
        )
    elif isinstance(data, str) and data.startswith("dr_snooze:"):
        handle_dr_command(
            chat_id, "/dr", ["snooze", data.split(":", 1)[1]], user_id
        )
    elif isinstance(data, str) and data.startswith("dr:"):
        if DR_ALLOWED_USER_IDS and user_id not in DR_ALLOWED_USER_IDS:
            send(chat_id, "❌ Usuario no autorizado para acciones DR.", with_keyboard=False)
            return
        parts = data.split(":")
        kind = parts[1] if len(parts) > 1 else ""
        drill_id = parts[2] if len(parts) > 2 else ""
        if kind == "shadow":
            send(
                chat_id,
                f"Para lanzar Shadow DR sin parar RedServer escribe:\n"
                f"<code>/dr shadow {escape(drill_id)} SHADOW</code>",
                with_keyboard=False,
            )
        elif kind == "cutover":
            send(
                chat_id,
                f"Para ejecutar el corte escribe:\n"
                f"<code>/dr cutover {escape(drill_id)} CUTOVER</code>",
                with_keyboard=False,
            )
        elif kind == "router":
            direction = parts[3] if len(parts) > 3 else "TARGET"
            send(
                chat_id,
                f"Cuando hayas cambiado el DNAT escribe:\n"
                f"<code>/dr router {escape(drill_id)} {escape(direction)}</code>",
                with_keyboard=False,
            )
        elif kind == "pass":
            handle_dr_command(chat_id, "/dr", ["pass", drill_id, "PASS"], user_id)
        elif kind == "fail":
            send(
                chat_id,
                f"Para registrar el fallo escribe:\n"
                f"<code>/dr fail {escape(drill_id)} FAIL motivo</code>",
                with_keyboard=False,
            )
        elif kind == "abort":
            handle_dr_command(chat_id, "/dr", ["abort", drill_id], user_id)
        elif kind == "recover":
            send(
                chat_id,
                f"Modo catástrofe. Confirma con:\n"
                f"<code>/dr recover {escape(drill_id)} RECOVER motivo</code>",
                with_keyboard=False,
            )
        elif kind == "check" and len(parts) >= 5:
            service = parts[3]
            result = parts[4]
            handle_dr_command(
                chat_id, "/dr", ["check", drill_id, service, result], user_id
            )


def setup_commands() -> None:
    commands = [
        {"command": "alerts", "description": "Show active alerts"},
        {"command": "containers", "description": "Show all containers and limits"},
        {"command": "backups", "description": "Show Backrest backup status"},
        {"command": "verify", "description": "Show restore verification result"},
        {"command": "silences", "description": "Show active silences"},
        {"command": "status", "description": "Alertmanager status and uptime"},
        {"command": "dr", "description": "DR: help, status, plan, validate, cutover"},
        {"command": "help", "description": "Show available commands"},
        {"command": "id", "description": "Show this chat ID"},
    ]
    payload = json.dumps(commands)
    try:
        telegram("setMyCommands", {"commands": payload})
        telegram(
            "setMyCommands",
            {
                "commands": payload,
                "scope": json.dumps({"type": "all_group_chats"}),
            },
        )
        telegram(
            "setChatMenuButton",
            {"menu_button": json.dumps({"type": "commands"})},
        )
        log("telegram commands menu configured")
    except Exception as error:
        log(f"could not configure telegram commands menu: {error}")


def poll() -> None:
    setup_commands()
    log(
        f"telegram bot started: alertmanager={ALERTMANAGER_URL} "
        f"allowed_chats={len(ALLOWED_CHATS)}"
    )
    offset = 0
    while True:
        params = {
            "timeout": POLL_TIMEOUT,
            "allowed_updates": json.dumps(["message", "callback_query"]),
        }
        if offset:
            params["offset"] = offset
        try:
            updates = telegram("getUpdates", params, timeout=POLL_TIMEOUT + 15)
        except Exception as error:
            log(f"getUpdates failed: {error}")
            time.sleep(5)
            continue
        for update in updates.get("result", []):
            offset = max(offset, int(update.get("update_id", 0)) + 1)
            try:
                if "message" in update and update["message"].get("text"):
                    message = update["message"]
                    handle_command(
                        message["chat"]["id"],
                        message["text"],
                        user_id=(message.get("from") or {}).get("id"),
                    )
                elif "callback_query" in update:
                    handle_callback(update["callback_query"])
            except Exception as error:
                log(f"update failed: {error}")


def self_test() -> None:
    print(format_alerts(fetch_alerts()))
    print()
    print(format_silences(fetch_silences()))
    print()
    print(format_status())


if __name__ == "__main__":
    if "--test" in sys.argv:
        self_test()
    else:
        poll()
