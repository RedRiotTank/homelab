"""Environment-backed configuration for the DR controller."""

from __future__ import annotations

import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


DEFAULT_NODES = ("node-primary", "node-secondary")
DEFAULT_PROFILES = ("drill-core", "standard", "full")
DEFAULT_REMINDER_DAYS = (14, 7, 1)


def _env_int(name: str, default: int, minimum: int = 0) -> int:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise ValueError(f"{name} must be an integer: {raw!r}") from exc
    if value < minimum:
        raise ValueError(f"{name} must be >= {minimum}: {value}")
    return value


def _env_list(name: str, default: tuple[str, ...]) -> tuple[str, ...]:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    return tuple(part.strip() for part in raw.split(",") if part.strip())


def _env_int_tuple(name: str, default: tuple[int, ...]) -> tuple[int, ...]:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    result: list[int] = []
    for part in raw.split(","):
        part = part.strip()
        if not part:
            continue
        try:
            result.append(int(part))
        except ValueError as exc:
            raise ValueError(f"{name} contains a non-integer: {part!r}") from exc
    if not result:
        raise ValueError(f"{name} cannot be empty")
    return tuple(sorted(set(result), reverse=True))


def _env_int_set(name: str, default: frozenset[int] = frozenset()) -> frozenset[int]:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    result: set[int] = set()
    for part in raw.split(","):
        part = part.strip()
        if not part:
            continue
        try:
            result.add(int(part))
        except ValueError as exc:
            raise ValueError(f"{name} contains a non-integer id: {part!r}") from exc
    return frozenset(result)


def _read_secret_file(path: str, age_identity_file: str = "") -> str:
    """Read a plain secret file or decrypt a .age file with the age CLI."""
    secret_path = Path(path)
    if not secret_path.exists():
        raise FileNotFoundError(f"secret file not found: {secret_path}")
    if secret_path.suffix == ".age":
        if not age_identity_file:
            raise ValueError(
                f"{secret_path} is encrypted but DR_AGE_IDENTITY_FILE is empty"
            )
        completed = subprocess.run(
            [
                "age",
                "--decrypt",
                "--identity",
                age_identity_file,
                str(secret_path),
            ],
            check=False,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        if completed.returncode != 0:
            raise RuntimeError(
                f"age could not decrypt {secret_path}: {completed.stderr.strip()}"
            )
        return completed.stdout.strip()
    return secret_path.read_text(encoding="utf-8").strip()


def _load_secret(
    direct_env: str,
    file_env: str,
    age_identity_file: str = "",
) -> str:
    direct = os.environ.get(direct_env, "").strip()
    if direct:
        return direct
    file_path = os.environ.get(file_env, "").strip()
    if file_path:
        return _read_secret_file(file_path, age_identity_file)
    return ""


def _load_telegram_config(age_identity_file: str) -> tuple[str, frozenset[int]]:
    """Reuse the existing Alertmanager Telegram config for token and chat."""
    file_path = (
        os.environ.get("DR_TELEGRAM_CONFIG_FILE", "").strip()
        or os.environ.get("TELEGRAM_CONFIG_FILE", "").strip()
    )
    if not file_path:
        return "", frozenset()
    text = _read_secret_file(file_path, age_identity_file)
    token_match = re.search(r"bot_token:\s*'([^']+)'", text) or re.search(
        r'bot_token:\s*"([^"]+)"', text
    )
    chat_match = re.search(r"chat_id:\s*(-?\d+)", text)
    token = token_match.group(1).strip() if token_match else ""
    chats = frozenset({int(chat_match.group(1))}) if chat_match else frozenset()
    return token, chats


@dataclass(frozen=True)
class Config:
    """Runtime configuration.

    Tests construct this directly with small overrides; production uses
    ``Config.from_env``.
    """

    db_path: str = "/var/lib/dr/dr.db"
    api_host: str = "0.0.0.0"
    api_port: int = 8787
    api_token: str = ""
    timezone: str = "Europe/Madrid"
    interval_months: int = 2
    reminder_days_before: tuple[int, ...] = DEFAULT_REMINDER_DAYS
    overdue_reminder_every_days: int = 3
    validation_window_hours: int = 72
    stage_max_age_hours: int = 24
    router_confirm_timeout_minutes: int = 15
    executor_stale_seconds: int = 120
    allowed_user_ids: frozenset[int] = frozenset()
    telegram_bot_token: str = ""
    telegram_chat_ids: frozenset[int] = frozenset()
    telegram_api_url: str = "https://api.telegram.org"
    nodes: tuple[str, ...] = DEFAULT_NODES
    profiles: tuple[str, ...] = DEFAULT_PROFILES
    default_node: str = "node-primary"
    default_profile: str = "drill-core"
    default_target: str = "crimson-kvm"
    snooze_days: int = 7
    tick_seconds: int = 300
    log_level: str = "INFO"
    last_successful_drill_at: str = ""
    bootstrap_due_at: str = ""
    age_identity_file: str = ""

    def __post_init__(self) -> None:
        if self.interval_months < 1:
            raise ValueError("interval_months must be >= 1")
        if self.overdue_reminder_every_days < 1:
            raise ValueError("overdue_reminder_every_days must be >= 1")
        if self.stage_max_age_hours < 1:
            raise ValueError("stage_max_age_hours must be >= 1")
        if self.router_confirm_timeout_minutes < 1:
            raise ValueError("router_confirm_timeout_minutes must be >= 1")
        if not self.reminder_days_before:
            raise ValueError("reminder_days_before cannot be empty")
        try:
            ZoneInfo(self.timezone)
        except ZoneInfoNotFoundError as exc:
            raise ValueError(f"unknown timezone: {self.timezone}") from exc
        if self.default_node and self.default_node not in self.nodes:
            raise ValueError(
                f"default_node {self.default_node!r} is not in nodes {self.nodes}"
            )
        if self.default_profile and self.default_profile not in self.profiles:
            raise ValueError(
                f"default_profile {self.default_profile!r} is not in profiles "
                f"{self.profiles}"
            )

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.timezone)

    @classmethod
    def from_env(cls) -> "Config":
        age_identity_file = os.environ.get("DR_AGE_IDENTITY_FILE", "").strip()
        telegram_config_token, telegram_config_chats = _load_telegram_config(
            age_identity_file
        )
        return cls(
            db_path=os.environ.get("DR_DB_PATH", "/var/lib/dr/dr.db"),
            api_host=os.environ.get("DR_API_HOST", "0.0.0.0"),
            api_port=_env_int("DR_API_PORT", 8787, minimum=1),
            api_token=_load_secret(
                "DR_API_TOKEN",
                "DR_API_TOKEN_FILE",
                age_identity_file,
            ),
            timezone=os.environ.get("DR_TIMEZONE", "Europe/Madrid"),
            interval_months=_env_int("DR_INTERVAL_MONTHS", 2, minimum=1),
            reminder_days_before=_env_int_tuple(
                "DR_REMINDER_DAYS", DEFAULT_REMINDER_DAYS
            ),
            overdue_reminder_every_days=_env_int(
                "DR_OVERDUE_EVERY_DAYS", 3, minimum=1
            ),
            validation_window_hours=_env_int(
                "DR_VALIDATION_HOURS", 72, minimum=1
            ),
            stage_max_age_hours=_env_int(
                "DR_STAGE_MAX_AGE_HOURS", 24, minimum=1
            ),
            router_confirm_timeout_minutes=_env_int(
                "DR_ROUTER_TIMEOUT_MINUTES", 15, minimum=1
            ),
            executor_stale_seconds=_env_int(
                "DR_EXECUTOR_STALE_SECONDS", 120, minimum=10
            ),
            allowed_user_ids=_env_int_set("DR_ALLOWED_USER_IDS"),
            telegram_bot_token=_load_secret(
                "DR_TELEGRAM_BOT_TOKEN",
                "DR_TELEGRAM_BOT_TOKEN_FILE",
                age_identity_file,
            )
            or telegram_config_token,
            telegram_chat_ids=_env_int_set("DR_TELEGRAM_CHAT_IDS")
            or telegram_config_chats,
            telegram_api_url=os.environ.get(
                "DR_TELEGRAM_API_URL", "https://api.telegram.org"
            ).rstrip("/"),
            nodes=_env_list("DR_NODES", DEFAULT_NODES),
            profiles=_env_list("DR_PROFILES", DEFAULT_PROFILES),
            default_node=os.environ.get("DR_DEFAULT_NODE", "node-primary"),
            default_profile=os.environ.get(
                "DR_DEFAULT_PROFILE", "drill-core"
            ),
            default_target=os.environ.get(
                "DR_DEFAULT_TARGET", "crimson-kvm"
            ),
            snooze_days=_env_int("DR_SNOOZE_DAYS", 7, minimum=1),
            tick_seconds=_env_int("DR_TICK_SECONDS", 300, minimum=10),
            log_level=os.environ.get("DR_LOG_LEVEL", "INFO").upper(),
            last_successful_drill_at=os.environ.get(
                "DR_LAST_SUCCESSFUL_DRILL_AT", ""
            ).strip(),
            bootstrap_due_at=os.environ.get("DR_BOOTSTRAP_DUE_AT", "").strip(),
            age_identity_file=age_identity_file,
        )

    def to_public_dict(self) -> dict[str, object]:
        """Configuration safe to expose through the API or UI."""
        return {
            "timezone": self.timezone,
            "interval_months": self.interval_months,
            "reminder_days_before": list(self.reminder_days_before),
            "overdue_reminder_every_days": self.overdue_reminder_every_days,
            "validation_window_hours": self.validation_window_hours,
            "stage_max_age_hours": self.stage_max_age_hours,
            "router_confirm_timeout_minutes": self.router_confirm_timeout_minutes,
            "nodes": list(self.nodes),
            "profiles": list(self.profiles),
            "default_node": self.default_node,
            "default_profile": self.default_profile,
            "default_target": self.default_target,
            "snooze_days": self.snooze_days,
            "api_auth_configured": bool(self.api_token),
            "telegram_configured": bool(
                self.telegram_bot_token and self.telegram_chat_ids
            ),
            "telegram_chat_configured": bool(self.telegram_chat_ids),
            "allowed_user_ids": sorted(self.allowed_user_ids),
        }
