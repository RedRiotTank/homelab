"""Application service: drill lifecycle, approvals, status and metrics.

Important Phase 1 invariant: nothing in this module starts a target, stops a
source, changes DNS or touches ingress. A plan is only created by an explicit
operator/API call, and an approval only changes the recorded state. Destructive
actions are deliberately absent until later phases.
"""

from __future__ import annotations

import calendar
import uuid
from datetime import datetime, timedelta
from typing import Any

from .config import Config
from .db import Database


class DrError(Exception):
    """Base class for expected controller errors."""


class ValidationError(DrError):
    """The caller sent invalid input."""


class NotFoundError(DrError):
    """The requested drill does not exist."""


class ConflictError(DrError):
    """Another drill already occupies the active slot."""


class AuthorizationError(DrError):
    """The operator is not allowed to perform this action."""


def add_months(value: datetime, months: int) -> datetime:
    """Add calendar months, clamping the day at the end of the month."""
    month_index = value.month - 1 + months
    year = value.year + month_index // 12
    month = month_index % 12 + 1
    day = min(value.day, calendar.monthrange(year, month)[1])
    return value.replace(year=year, month=month, day=day)


def _parse_iso(value: str, tz) -> datetime | None:
    if not value:
        return None
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=tz)
    return parsed.astimezone(tz)


def _format_local(value: datetime | None, tz) -> str:
    if value is None:
        return "never"
    return value.astimezone(tz).strftime("%Y-%m-%d %H:%M %Z")


def _format_date(value: datetime | None, tz) -> str:
    if value is None:
        return "unknown"
    return value.astimezone(tz).strftime("%Y-%m-%d")


class DrService:
    def __init__(self, db: Database, config: Config):
        self.db = db
        self.config = config

    # ------------------------------------------------------------------
    # Bootstrap and status
    # ------------------------------------------------------------------
    def initialize(self, now: datetime | None = None) -> None:
        now = now or datetime.now(self.config.tz)
        if self.config.last_successful_drill_at:
            if not self.db.get_setting("last_successful_drill_at"):
                self.db.set_setting(
                    "last_successful_drill_at",
                    self.config.last_successful_drill_at,
                )
        if not self.db.get_setting("last_successful_drill_at"):
            if not self.db.get_setting("bootstrap_due_at"):
                # No previous drill date was supplied: start overdue by one
                # day so the first scheduler tick exercises overdue alerts.
                self.db.set_setting(
                    "bootstrap_due_at",
                    self.config.bootstrap_due_at
                    or (now - timedelta(days=1)).isoformat(),
                )

    def last_successful_drill(self) -> datetime | None:
        return _parse_iso(
            self.db.get_setting("last_successful_drill_at"), self.config.tz
        )

    def due_at(self, now: datetime | None = None) -> datetime:
        now = now or datetime.now(self.config.tz)
        last_success = self.last_successful_drill()
        if last_success:
            return add_months(last_success, self.config.interval_months)
        bootstrap = _parse_iso(
            self.db.get_setting("bootstrap_due_at"), self.config.tz
        )
        return bootstrap or now

    def snoozed_until(self) -> datetime | None:
        return _parse_iso(
            self.db.get_setting("snoozed_until"), self.config.tz
        )

    def status(self, now: datetime | None = None) -> dict[str, Any]:
        self.initialize(now)
        now = now or datetime.now(self.config.tz)
        due = self.due_at(now)
        days_until = (due.date() - now.date()).days
        snoozed = self.snoozed_until()
        active = self.db.active_drill()
        last_success = self.last_successful_drill()

        if active:
            state = str(active["status"]).lower()
        elif snoozed and now < snoozed:
            state = "snoozed"
        elif days_until < 0:
            state = "overdue"
        elif days_until <= max(self.config.reminder_days_before):
            state = "due_soon"
        else:
            state = "idle"

        now_epoch = now.timestamp()
        last_success_epoch = last_success.timestamp() if last_success else 0.0
        due_epoch = due.timestamp()
        snoozed_epoch = snoozed.timestamp() if snoozed else 0.0
        last_reminder = self.db.last_reminder_at()
        last_reminder_epoch = (
            _parse_iso(last_reminder, self.config.tz).timestamp()
            if last_reminder
            else 0.0
        )

        return {
            "up": True,
            "service": "dr-controller",
            "version": "0.1.0",
            "phase": "1",
            "now": now.isoformat(),
            "now_timestamp_seconds": now_epoch,
            "timezone": self.config.timezone,
            "state": state,
            "last_successful_drill_at": (
                last_success.isoformat() if last_success else None
            ),
            "last_successful_drill_at_display": _format_local(
                last_success, self.config.tz
            ),
            "last_successful_drill_timestamp_seconds": last_success_epoch,
            "next_due_at": due.isoformat(),
            "next_due_at_display": _format_local(due, self.config.tz),
            "next_due_timestamp_seconds": due_epoch,
            "days_until": days_until,
            "days_remaining": days_until,
            "snoozed_until": snoozed.isoformat() if snoozed else None,
            "snoozed_until_timestamp_seconds": snoozed_epoch,
            "active_drill": active,
            "drills_total": self.db.count_drills_by_status(),
            "reminders_sent_total": self.db.count_reminders(),
            "last_reminder_timestamp_seconds": last_reminder_epoch,
            "validation_window_hours": self.config.validation_window_hours,
            "interval_months": self.config.interval_months,
            "reminder_days_before": list(self.config.reminder_days_before),
            "overdue_reminder_every_days": self.config.overdue_reminder_every_days,
            "bot_enabled": bool(
                self.config.telegram_bot_token and self.config.telegram_chat_ids
            ),
            "config": self.config.to_public_dict(),
        }

    # ------------------------------------------------------------------
    # Operator actions
    # ------------------------------------------------------------------
    def _authorize(self, user_id: int | None) -> int:
        if user_id is None:
            raise AuthorizationError("missing operator user id")
        try:
            numeric = int(user_id)
        except (TypeError, ValueError) as exc:
            raise AuthorizationError("invalid operator user id") from exc
        if numeric not in self.config.allowed_user_ids:
            raise AuthorizationError(f"user {numeric} is not authorized")
        return numeric

    def _get_drill(self, drill_id: str) -> dict[str, Any]:
        drill = self.db.get_drill(drill_id)
        if not drill:
            raise NotFoundError(f"drill {drill_id!r} not found")
        return drill

    def _assert_confirm(self, drill: dict[str, Any], confirm: str) -> None:
        if str(confirm or "").strip().lower() != str(drill["node"]).lower():
            raise ValidationError(
                f"confirmation must match the node name: {drill['node']}"
            )

    def create_plan(
        self,
        *,
        node: str,
        profile: str | None = None,
        target: str | None = None,
        requested_by: int | None = None,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Create an explicit plan in AWAITING_APPROVAL. Never executes."""
        now = now or datetime.now(self.config.tz)
        node = (node or "").strip().lower()
        profile = (profile or self.config.default_profile).strip()
        target = (target or self.config.default_target).strip()
        if node not in self.config.nodes:
            raise ValidationError(
                f"unknown node {node!r}; allowed: {', '.join(self.config.nodes)}"
            )
        if profile not in self.config.profiles:
            raise ValidationError(
                f"unknown profile {profile!r}; allowed: "
                f"{', '.join(self.config.profiles)}"
            )
        if not target:
            raise ValidationError("target cannot be empty")
        if self.db.active_drill():
            raise ConflictError("another drill is already awaiting approval or approved")

        drill_id = (
            "dr-"
            + now.strftime("%Y%m%d-%H%M%S")
            + "-"
            + uuid.uuid4().hex[:4]
        )
        drill = self.db.create_drill(
            drill_id=drill_id,
            node=node,
            profile=profile,
            target=target,
            requested_by=requested_by,
            now=now,
            metadata={
                "phase": "1",
                "execution": "not-implemented",
                "source": "explicit-operator-request",
            },
        )
        self.db.log_event(
            drill_id=drill_id,
            kind="plan_created",
            message=(
                f"Plan created for {node} ({profile}, target {target}); "
                "no execution has started."
            ),
            now=now,
            actor=requested_by,
        )
        return drill

    def approve(
        self,
        drill_id: str,
        *,
        user_id: int,
        confirm: str,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Record an explicit approval. It does not execute the drill."""
        now = now or datetime.now(self.config.tz)
        operator = self._authorize(user_id)
        drill = self._get_drill(drill_id)
        if drill["status"] != "AWAITING_APPROVAL":
            raise ConflictError(
                f"drill {drill_id} is {drill['status']}, not awaiting approval"
            )
        self._assert_confirm(drill, confirm)
        updated = self.db.update_drill(
            drill_id,
            status="APPROVED",
            approved_at=now.isoformat(),
            approved_by=operator,
        )
        self.db.log_event(
            drill_id=drill_id,
            kind="approved",
            message=(
                "Approval recorded. Phase 1 does not stage or cut over; "
                "destructive execution remains disabled."
            ),
            now=now,
            actor=operator,
        )
        return updated  # type: ignore[return-value]

    def cancel(
        self,
        drill_id: str,
        *,
        user_id: int,
        reason: str = "",
        now: datetime | None = None,
    ) -> dict[str, Any]:
        now = now or datetime.now(self.config.tz)
        operator = self._authorize(user_id)
        drill = self._get_drill(drill_id)
        if drill["status"] not in ("AWAITING_APPROVAL", "APPROVED"):
            raise ConflictError(
                f"drill {drill_id} is {drill['status']} and cannot be cancelled"
            )
        updated = self.db.update_drill(
            drill_id,
            status="CANCELLED",
            reason=reason.strip()[:500],
        )
        self.db.log_event(
            drill_id=drill_id,
            kind="cancelled",
            message=f"Drill cancelled. Reason: {reason.strip() or 'not provided'}",
            now=now,
            actor=operator,
        )
        return updated  # type: ignore[return-value]

    def complete(
        self,
        drill_id: str,
        *,
        user_id: int,
        confirm: str,
        result: str,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Record a manual result for the Phase 1 countdown test.

        This does not run any recovery. A pass resets the 2-month countdown; a
        failure keeps the existing countdown and is recorded.
        """
        now = now or datetime.now(self.config.tz)
        operator = self._authorize(user_id)
        drill = self._get_drill(drill_id)
        if drill["status"] != "APPROVED":
            raise ConflictError(
                f"drill {drill_id} is {drill['status']}, not approved"
            )
        self._assert_confirm(drill, confirm)
        result = (result or "").strip().lower()
        if result not in ("pass", "fail"):
            raise ValidationError("result must be 'pass' or 'fail'")

        status = "COMPLETED" if result == "pass" else "FAILED"
        updated = self.db.update_drill(
            drill_id,
            status=status,
            completed_at=now.isoformat(),
            result=result,
        )
        if result == "pass":
            self.db.set_setting("last_successful_drill_at", now.isoformat())
            self.db.set_setting("snoozed_until", "")
        self.db.log_event(
            drill_id=drill_id,
            kind=f"completed_{result}",
            message=(
                f"Manual Phase 1 result recorded: {result}. "
                "No recovery action was performed."
            ),
            now=now,
            actor=operator,
        )
        return updated  # type: ignore[return-value]

    def snooze(
        self,
        *,
        user_id: int,
        days: int | None = None,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        now = now or datetime.now(self.config.tz)
        operator = self._authorize(user_id)
        days = self.config.snooze_days if days is None else int(days)
        if days < 1 or days > 90:
            raise ValidationError("snooze days must be between 1 and 90")
        until = now + timedelta(days=days)
        self.db.set_setting("snoozed_until", until.isoformat())
        self.db.log_event(
            drill_id=None,
            kind="snoozed",
            message=f"DR reminders snoozed until {until.isoformat()}",
            now=now,
            actor=operator,
        )
        return {"snoozed_until": until.isoformat(), "days": days}

    # ------------------------------------------------------------------
    # Read-only helpers
    # ------------------------------------------------------------------
    def list_drills(self, limit: int = 20) -> list[dict[str, Any]]:
        return self.db.list_drills(limit=limit)

    def get_drill(self, drill_id: str) -> dict[str, Any]:
        return self._get_drill(drill_id)

    def get_drill_events(self, drill_id: str, limit: int = 50) -> list[dict[str, Any]]:
        self._get_drill(drill_id)
        return self.db.list_events(drill_id=drill_id, limit=limit)

    def format_status(self, now: datetime | None = None) -> str:
        status = self.status(now)
        icon = {
            "idle": "🟢",
            "due_soon": "🟠",
            "overdue": "🔴",
            "snoozed": "😴",
            "awaiting_approval": "⏳",
            "approved": "✅",
        }.get(status["state"], "⚪")
        lines = [
            f"{icon} <b>DR status</b>: {status['state'].replace('_', ' ').upper()}",
            f"Last successful drill: <b>{status['last_successful_drill_at_display']}</b>",
            f"Next due: <b>{status['next_due_at_display']}</b>",
        ]
        days = status["days_until"]
        if days < 0:
            lines.append(f"Overdue by <b>{abs(days)}</b> day(s).")
        elif days == 0:
            lines.append("Due <b>today</b>.")
        else:
            lines.append(f"Days remaining: <b>{days}</b>.")
        if status["snoozed_until"]:
            lines.append(f"Snoozed until: {status['snoozed_until']}")
        active = status["active_drill"]
        if active:
            lines.append(
                f"Active drill: <code>{active['id']}</code> "
                f"({active['node']}, {active['profile']}, {active['status']})"
            )
        lines.append(
            f"Reminders sent: {status['reminders_sent_total']} · "
            f"Controller: {status['timezone']}"
        )
        lines.append(
            "\n<i>Phase 1 is non-destructive. No drill starts automatically.</i>"
        )
        return "\n".join(lines)

    def format_plan(self, drill: dict[str, Any]) -> str:
        return (
            f"🗓 <b>DR plan created</b>\n"
            f"ID: <code>{drill['id']}</code>\n"
            f"Node: <b>{drill['node']}</b>\n"
            f"Profile: <b>{drill['profile']}</b>\n"
            f"Target: <b>{drill['target']}</b>\n"
            f"Status: <b>{drill['status']}</b>\n\n"
            f"To approve, type:\n"
            f"<code>/dr_approve {drill['id']} {drill['node']}</code>\n\n"
            "<i>Approval only records state in Phase 1. It does not stage, "
            "cut over, stop services or change DNS.</i>"
        )

    def format_history(self, limit: int = 10) -> str:
        drills = self.list_drills(limit=limit)
        if not drills:
            return "📭 No DR plans recorded."
        lines = ["🗂 <b>DR history</b>"]
        for drill in drills:
            lines.append(
                f"• <code>{drill['id']}</code> · {drill['node']} · "
                f"{drill['profile']} · <b>{drill['status']}</b>"
            )
        return "\n".join(lines)
