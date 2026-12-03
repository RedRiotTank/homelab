"""Prometheus text exposition for the DR controller."""

from __future__ import annotations

from typing import Any


def _escape(value: object) -> str:
    return str(value).replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


def render_metrics(status: dict[str, Any]) -> str:
    lines: list[str] = []

    def metric(name: str, metric_type: str, help_text: str) -> None:
        lines.append(f"# HELP {name} {help_text}")
        lines.append(f"# TYPE {name} {metric_type}")

    metric("dr_controller_up", "gauge", "DR controller is running")
    lines.append("dr_controller_up 1")

    metric(
        "dr_last_successful_drill_timestamp_seconds",
        "gauge",
        "Unix timestamp of the last successful DR drill",
    )
    lines.append(
        "dr_last_successful_drill_timestamp_seconds "
        f"{status.get('last_successful_drill_timestamp_seconds', 0):.0f}"
    )

    metric(
        "dr_next_due_timestamp_seconds",
        "gauge",
        "Unix timestamp of the next mandatory DR drill",
    )
    lines.append(
        "dr_next_due_timestamp_seconds "
        f"{status.get('next_due_timestamp_seconds', 0):.0f}"
    )

    metric("dr_days_remaining", "gauge", "Days until the next mandated DR drill")
    lines.append(f"dr_days_remaining {status.get('days_until', 0)}")

    metric("dr_state", "gauge", "Current DR controller state (1 for active state)")
    lines.append(
        f'dr_state{{state="{_escape(status.get("state", "unknown"))}"}} 1'
    )

    metric("dr_active_drill", "gauge", "Active drill information")
    active = status.get("active_drill")
    if active:
        labels = (
            f'node="{_escape(active.get("node", ""))}",'
            f'profile="{_escape(active.get("profile", ""))}",'
            f'status="{_escape(active.get("status", ""))}"'
        )
        lines.append(f"dr_active_drill{{{labels}}} 1")

    metric("dr_drills_total", "counter", "Total drill plans by status")
    for state, count in sorted((status.get("drills_total") or {}).items()):
        lines.append(f'dr_drills_total{{status="{_escape(state)}"}} {int(count)}')

    metric("dr_reminders_sent_total", "counter", "Reminders delivered")
    lines.append(
        f"dr_reminders_sent_total {int(status.get('reminders_sent_total', 0))}"
    )

    metric(
        "dr_last_reminder_timestamp_seconds",
        "gauge",
        "Unix timestamp of the last delivered reminder",
    )
    lines.append(
        "dr_last_reminder_timestamp_seconds "
        f"{status.get('last_reminder_timestamp_seconds', 0):.0f}"
    )

    metric(
        "dr_snoozed_until_timestamp_seconds",
        "gauge",
        "Unix timestamp until which reminders are snoozed (0 if not snoozed)",
    )
    lines.append(
        "dr_snoozed_until_timestamp_seconds "
        f"{status.get('snoozed_until_timestamp_seconds', 0):.0f}"
    )

    metric(
        "dr_validation_window_hours",
        "gauge",
        "Human validation window in hours",
    )
    lines.append(
        f"dr_validation_window_hours {int(status.get('validation_window_hours', 0))}"
    )

    metric("dr_interval_months", "gauge", "Mandatory DR interval in months")
    lines.append(f"dr_interval_months {int(status.get('interval_months', 0))}")

    metric("dr_bot_enabled", "gauge", "Telegram bot is configured and enabled")
    lines.append(f"dr_bot_enabled {1 if status.get('bot_enabled') else 0}")

    metric("dr_executor_online", "gauge", "Phase 3 local executor heartbeat is fresh")
    lines.append(
        f"dr_executor_online {1 if status.get('executor_online') else 0}"
    )

    lines.append("")
    return "\n".join(lines)
