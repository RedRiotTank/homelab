"""Application service: drill lifecycle, approvals, status and metrics.

Important Phase 1 invariant: nothing in this module starts a target, stops a
source, changes DNS or touches ingress. A plan is only created by an explicit
operator/API call, and an approval only changes the recorded state. Destructive
actions are deliberately absent until later phases.
"""

from __future__ import annotations

import calendar
import html
import json
import re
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
        self.notifier: Any = None

    def set_notifier(self, notifier: Any) -> None:
        self.notifier = notifier

    def _notify(self, text: str, reply_markup: dict[str, Any] | None = None) -> None:
        if self.notifier is None:
            return
        try:
            self.notifier.send(text, kind="drill", reply_markup=reply_markup)
        except Exception:
            # Notification failures must never break a state transition.
            import logging

            logging.getLogger("dr-controller").exception("notify failed")

    @staticmethod
    def _metadata(drill: dict[str, Any]) -> dict[str, Any]:
        try:
            value = json.loads(drill.get("metadata") or "{}")
            return value if isinstance(value, dict) else {}
        except (TypeError, ValueError):
            return {}

    def _update_metadata(self, drill_id: str, **values: Any) -> dict[str, Any]:
        drill = self._get_drill(drill_id)
        metadata = self._metadata(drill)
        metadata.update(values)
        updated = self.db.update_drill(
            drill_id, metadata=json.dumps(metadata, sort_keys=True)
        )
        return updated  # type: ignore[return-value]

    def _queue_job(
        self,
        drill_id: str,
        action: str,
        payload: dict[str, Any],
        now: datetime,
    ) -> dict[str, Any]:
        job_id = (
            "job-"
            + now.strftime("%Y%m%d-%H%M%S")
            + "-"
            + uuid.uuid4().hex[:6]
        )
        return self.db.enqueue_job(
            job_id=job_id,
            drill_id=drill_id,
            action=action,
            payload=payload,
            now=now,
        )

    def _transition(
        self,
        drill_id: str,
        status: str,
        now: datetime,
        **fields: Any,
    ) -> dict[str, Any]:
        updated = self.db.update_drill(drill_id, status=status, **fields)
        if updated is None:
            raise NotFoundError(f"drill {drill_id!r} not found")
        self.db.log_event(
            drill_id=drill_id,
            kind=f"state_{status.lower()}",
            message=f"State changed to {status}",
            now=now,
            data={"status": status},
        )
        return updated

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
            "phase": "3",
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
            "executor_online": self.executor_online(now),
            "executor_last_seen": self.db.get_setting("executor_last_seen"),
            "executor_id": self.db.get_setting("executor_id"),
            "bot_enabled": bool(
                self.config.telegram_bot_token and self.config.telegram_chat_ids
            ),
            "config": self.config.to_public_dict(),
        }

    def executor_online(self, now: datetime | None = None) -> bool:
        now = now or datetime.now(self.config.tz)
        last = _parse_iso(self.db.get_setting("executor_last_seen"), self.config.tz)
        if last is None:
            return False
        return (now - last).total_seconds() <= self.config.executor_stale_seconds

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
                "phase": "3",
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
        """Typed approval that queues the real isolated staging job."""
        now = now or datetime.now(self.config.tz)
        operator = self._authorize(user_id)
        drill = self._get_drill(drill_id)
        if drill["status"] != "AWAITING_APPROVAL":
            raise ConflictError(
                f"drill {drill_id} is {drill['status']}, not awaiting approval"
            )
        self._assert_confirm(drill, confirm)
        metadata = self._metadata(drill)
        updated = self.db.update_drill(
            drill_id,
            status="STAGING",
            approved_at=now.isoformat(),
            approved_by=operator,
            metadata=json.dumps(
                {
                    **metadata,
                    "phase": "3",
                    "execution": "staging-queued",
                    "source": "explicit-operator-request",
                },
                sort_keys=True,
            ),
        )
        self._queue_job(
            drill_id,
            "stage",
            {
                "node": drill["node"],
                "profile": drill["profile"],
                "target": drill["target"],
                "repo": metadata.get("repo") or "",
                "keep": True,
            },
            now,
        )
        self.db.log_event(
            drill_id=drill_id,
            kind="staging_requested",
            message="Typed approval received; isolated staging job queued.",
            now=now,
            actor=operator,
        )
        self._notify(
            f"⏳ <b>Staging iniciado</b>\n"
            f"Drill: <code>{drill_id}</code>\n"
            f"Nodo: <b>{drill['node']}</b> · Target: <b>{drill['target']}</b>\n"
            "La VM se restaurará con <code>drctl stage --keep</code>."
        )
        return updated  # type: ignore[return-value]

    # ------------------------------------------------------------------
    # Phase 3: cutover, validation, rollback, recover
    # ------------------------------------------------------------------
    def _job_payload(self, drill: dict[str, Any]) -> dict[str, Any]:
        metadata = self._metadata(drill)
        return {
            "node": drill["node"],
            "profile": drill["profile"],
            "target": drill["target"],
            "repo": metadata.get("repo") or "",
            "drill_id": drill["id"],
            "mode": metadata.get("mode") or "drill",
        }

    def start_cutover(
        self,
        drill_id: str,
        *,
        user_id: int,
        confirm: str,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        now = now or datetime.now(self.config.tz)
        operator = self._authorize(user_id)
        drill = self._get_drill(drill_id)
        if drill["status"] != "STAGED":
            raise ConflictError(f"drill {drill_id} is {drill['status']}, not STAGED")
        if str(confirm or "").strip().upper() != "CUTOVER":
            raise ValidationError("confirmation must be the literal CUTOVER")
        staged_at = _parse_iso(str(drill.get("staged_at") or ""), self.config.tz)
        if staged_at is None:
            raise ConflictError("staged_at is missing; stage the drill again")
        age_hours = (now - staged_at).total_seconds() / 3600
        if age_hours > self.config.stage_max_age_hours:
            raise ConflictError(
                f"staging is {age_hours:.1f}h old; maximum is "
                f"{self.config.stage_max_age_hours}h"
            )
        if self.db.queued_job_count():
            raise ConflictError("another job is already queued")
        updated = self._transition(
            drill_id,
            "CUTTING_OVER",
            now,
            cutover_at=now.isoformat(),
        )
        self._queue_job(drill_id, "cutover", self._job_payload(drill), now)
        self.db.log_event(
            drill_id=drill_id,
            kind="cutover_requested",
            message="Second typed confirmation received; cutover job queued.",
            now=now,
            actor=operator,
        )
        self._notify(
            f"✂️ <b>Cutover iniciado</b>\nDrill: <code>{drill_id}</code>\n"
            "Congelando origen, activando target y preparando DNS/router."
        )
        return updated

    def start_shadow(
        self,
        drill_id: str,
        *,
        user_id: int,
        confirm: str,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Start Shadow DR validation from a staged target.

        This is deliberately separate from cutover: source services are never
        frozen, target Tailscale is never started and the router is untouched.
        """
        now = now or datetime.now(self.config.tz)
        operator = self._authorize(user_id)
        drill = self._get_drill(drill_id)
        if drill["status"] != "STAGED":
            raise ConflictError(f"drill {drill_id} is {drill['status']}, not STAGED")
        if str(confirm or "").strip().upper() != "SHADOW":
            raise ValidationError("confirmation must be the literal SHADOW")
        staged_at = _parse_iso(str(drill.get("staged_at") or ""), self.config.tz)
        if staged_at is None:
            raise ConflictError("staged_at is missing; stage the drill again")
        age_hours = (now - staged_at).total_seconds() / 3600
        if age_hours > self.config.stage_max_age_hours:
            raise ConflictError(
                f"staging is {age_hours:.1f}h old; maximum is "
                f"{self.config.stage_max_age_hours}h"
            )
        if self.db.queued_job_count():
            raise ConflictError("another job is already queued")
        metadata = self._metadata(drill)
        metadata.update(
            {
                "mode": "shadow",
                "shadow_requested_at": now.isoformat(),
            }
        )
        updated = self._transition(
            drill_id,
            "SHADOW_STARTING",
            now,
            metadata=json.dumps(metadata, sort_keys=True),
        )
        payload = self._job_payload(drill)
        payload["mode"] = "shadow"
        self._queue_job(drill_id, "shadow_start", payload, now)
        self.db.log_event(
            drill_id=drill_id,
            kind="shadow_requested",
            message=(
                "Shadow DR requested with typed confirmation; source stays "
                "online, target Tailscale stays off and router is untouched."
            ),
            now=now,
            actor=operator,
        )
        self._notify(
            f"🧪 <b>Shadow DR iniciado</b>\n"
            f"Drill: <code>{drill_id}</code>\n"
            "RedServer sigue online; sin Tailscale en target y sin tocar router/DNAT. "
            "Se publicarán alias <code>dr-*</code> y DNS temporal."
        )
        return updated  # type: ignore[return-value]

    def _start_shadow_cleanup(
        self,
        drill: dict[str, Any],
        *,
        result: str,
        reason: str,
        now: datetime,
        actor: int | None = None,
    ) -> dict[str, Any]:
        drill_id = drill["id"]
        if drill["status"] not in (
            "SHADOW_STARTING",
            "AWAITING_SHADOW_VALIDATION",
        ):
            raise ConflictError(
                f"drill {drill_id} is {drill['status']} and cannot clean up shadow"
            )
        metadata = self._metadata(drill)
        metadata.update({"mode": "shadow", "shadow_result": result})
        updated = self._transition(
            drill_id,
            "SHADOW_CLEANING",
            now,
            result=result,
            reason=reason[:500],
            rollback_at=now.isoformat(),
            metadata=json.dumps(metadata, sort_keys=True),
        )
        payload = self._job_payload(drill)
        payload["mode"] = "shadow"
        self._queue_job(drill_id, "shadow_cleanup", payload, now)
        self.db.log_event(
            drill_id=drill_id,
            kind="shadow_cleanup_requested",
            message=f"Shadow cleanup requested ({result}): {reason or 'no reason'}",
            now=now,
            actor=actor,
        )
        self._notify(
            f"🧹 <b>Shadow cleanup iniciado</b>\n"
            f"Drill: <code>{drill_id}</code>\n"
            f"Resultado: <b>{result}</b>\n"
            "Se retiran los DNS dr-* y alias NPM; RedServer permanece online."
        )
        return updated  # type: ignore[return-value]

    def router_confirm(
        self,
        drill_id: str,
        *,
        user_id: int,
        direction: str,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        now = now or datetime.now(self.config.tz)
        operator = self._authorize(user_id)
        drill = self._get_drill(drill_id)
        direction = str(direction or "").strip().upper()
        if direction == "TARGET":
            if drill["status"] != "AWAITING_ROUTER":
                raise ConflictError("drill is not waiting for target DNAT")
            updated = self._transition(drill_id, "VERIFYING_INGRESS", now)
            payload = self._job_payload(drill)
            payload["direction"] = "TARGET"
            self._queue_job(drill_id, "verify_ingress", payload, now)
        elif direction == "SOURCE":
            if drill["status"] != "AWAITING_ROUTER_BACK":
                raise ConflictError("drill is not waiting for source DNAT")
            updated = self._transition(drill_id, "VERIFYING_SOURCE", now)
            payload = self._job_payload(drill)
            payload["direction"] = "SOURCE"
            self._queue_job(drill_id, "start_source", payload, now)
        else:
            raise ValidationError("direction must be TARGET or SOURCE")
        self.db.log_event(
            drill_id=drill_id,
            kind=f"router_confirmed_{direction.lower()}",
            message=f"Operator confirmed DNAT direction {direction}.",
            now=now,
            actor=operator,
        )
        return updated

    def record_check(
        self,
        drill_id: str,
        *,
        user_id: int,
        service: str,
        result: str,
        note: str = "",
        now: datetime | None = None,
    ) -> dict[str, Any]:
        now = now or datetime.now(self.config.tz)
        operator = self._authorize(user_id)
        drill = self._get_drill(drill_id)
        if drill["status"] not in (
            "AWAITING_VALIDATION",
            "AWAITING_SHADOW_VALIDATION",
        ):
            raise ConflictError("drill is not awaiting validation")
        service = str(service or "").strip()
        result = str(result or "").strip().lower()
        if not service:
            raise ValidationError("service is required")
        if result not in ("pass", "fail"):
            raise ValidationError("result must be pass or fail")
        configured = [
            item
            for item in self._metadata(drill).get("validation_services") or []
            if isinstance(item, dict)
        ]
        known = {str(item.get("name")) for item in configured}
        if service.isdigit() and configured:
            index = int(service)
            if index < 0 or index >= len(configured):
                raise ValidationError(f"service index out of range: {service}")
            service = str(configured[index].get("name") or service)
        if known and service not in known:
            raise ValidationError(f"unknown service {service!r}")
        check = self.db.set_check(
            drill_id=drill_id,
            service=service,
            status=result,
            note=note,
            actor=operator,
            now=now,
        )
        self.db.log_event(
            drill_id=drill_id,
            kind=f"check_{result}",
            message=f"{service}: {result} {note}".strip(),
            now=now,
            actor=operator,
        )
        return check

    def _start_rollback(
        self,
        drill: dict[str, Any],
        *,
        result: str,
        reason: str,
        now: datetime,
        actor: int | None = None,
    ) -> dict[str, Any]:
        drill_id = drill["id"]
        metadata = self._metadata(drill)
        if drill["status"] not in (
            "CUTTING_OVER",
            "AWAITING_ROUTER",
            "VERIFYING_INGRESS",
            "AWAITING_VALIDATION",
        ):
            raise ConflictError(
                f"drill {drill_id} is {drill['status']} and cannot roll back"
            )
        updated = self._transition(
            drill_id,
            "ROLLING_BACK",
            now,
            rollback_at=now.isoformat(),
            result=result,
            reason=reason[:500],
            metadata=json.dumps({**metadata, "mode": "drill"}, sort_keys=True),
        )
        self._queue_job(drill_id, "rollback", self._job_payload(drill), now)
        self.db.log_event(
            drill_id=drill_id,
            kind="rollback_requested",
            message=f"Rollback requested ({result}): {reason or 'no reason'}",
            now=now,
            actor=actor,
        )
        self._notify(
            f"🛑 <b>Rollback iniciado</b>\nDrill: <code>{drill_id}</code>\n"
            f"Resultado: <b>{result}</b>\n"
            "Se revertirá DNS/router y se comprobará RedServer antes de destruir la VM."
        )
        return updated

    def pass_validation(
        self,
        drill_id: str,
        *,
        user_id: int,
        confirm: str,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        now = now or datetime.now(self.config.tz)
        operator = self._authorize(user_id)
        if str(confirm or "").strip().upper() != "PASS":
            raise ValidationError("confirmation must be the literal PASS")
        drill = self._get_drill(drill_id)
        if drill["status"] not in (
            "AWAITING_VALIDATION",
            "AWAITING_SHADOW_VALIDATION",
        ):
            raise ConflictError("drill is not awaiting validation")
        services = [
            item
            for item in self._metadata(drill).get("validation_services") or []
            if isinstance(item, dict)
        ]
        checks = {item["service"]: item["status"] for item in self.db.list_checks(drill_id)}
        missing = [
            item["name"]
            for item in services
            if item.get("mandatory", True) and checks.get(item["name"]) != "pass"
        ]
        if missing:
            raise ValidationError(
                "mandatory checks not passed: " + ", ".join(missing)
            )
        if drill["status"] == "AWAITING_SHADOW_VALIDATION":
            return self._start_shadow_cleanup(
                drill,
                result="pass",
                reason="shadow validation passed",
                now=now,
                actor=operator,
            )
        return self._start_rollback(
            drill,
            result="pass",
            reason="human validation passed",
            now=now,
            actor=operator,
        )

    def fail_validation(
        self,
        drill_id: str,
        *,
        user_id: int,
        reason: str,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        now = now or datetime.now(self.config.tz)
        operator = self._authorize(user_id)
        drill = self._get_drill(drill_id)
        if drill["status"] == "AWAITING_SHADOW_VALIDATION":
            return self._start_shadow_cleanup(
                drill,
                result="fail",
                reason=reason or "shadow validation failed",
                now=now,
                actor=operator,
            )
        return self._start_rollback(
            drill,
            result="fail",
            reason=reason or "human validation failed",
            now=now,
            actor=operator,
        )

    def abort(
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
        if drill["status"] == "AWAITING_SHADOW_VALIDATION":
            return self._start_shadow_cleanup(
                drill,
                result="abort",
                reason=reason or "operator abort",
                now=now,
                actor=operator,
            )
        return self._start_rollback(
            drill,
            result="abort",
            reason=reason or "operator abort",
            now=now,
            actor=operator,
        )

    def recover(
        self,
        drill_id: str,
        *,
        user_id: int,
        confirm: str,
        reason: str,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        now = now or datetime.now(self.config.tz)
        operator = self._authorize(user_id)
        if str(confirm or "").strip().upper() != "RECOVER":
            raise ValidationError("confirmation must be the literal RECOVER")
        drill = self._get_drill(drill_id)
        if drill["status"] not in ("AWAITING_VALIDATION", "FAILED_SAFE"):
            raise ConflictError(
                f"drill {drill_id} is {drill['status']} and cannot be recovered"
            )
        metadata = self._metadata(drill)
        updated = self._transition(
            drill_id,
            "RECOVERING",
            now,
            metadata=json.dumps({**metadata, "mode": "recover"}, sort_keys=True),
        )
        payload = self._job_payload(drill)
        payload["mode"] = "recover"
        self._queue_job(drill_id, "recover", payload, now)
        self.db.log_event(
            drill_id=drill_id,
            kind="recover_requested",
            message=f"Catastrophe recovery requested: {reason}",
            now=now,
            actor=operator,
        )
        self._notify(
            f"🚨 <b>Modo RECOVER</b>\nDrill: <code>{drill_id}</code>\n"
            "No se revertirá a RedServer. El target queda como producción."
        )
        return updated

    def finish_job(
        self,
        job_id: str,
        *,
        executor_id: str,
        status: str,
        result: dict[str, Any] | None = None,
        error: str = "",
        now: datetime | None = None,
    ) -> dict[str, Any]:
        now = now or datetime.now(self.config.tz)
        job = self.db.get_job(job_id)
        if not job:
            raise NotFoundError(f"job {job_id!r} not found")
        if job["status"] != "running":
            raise ConflictError(f"job {job_id} is {job['status']}, not running")
        if job["executor_id"] and job["executor_id"] != executor_id:
            raise ConflictError("job is owned by another executor")
        status = str(status or "").lower()
        if status not in ("ok", "failed"):
            raise ValidationError("job status must be ok or failed")
        self.db.finish_job(
            job_id,
            status=status,
            result=result or {},
            error=error,
            now=now,
        )
        drill = self._get_drill(job["drill_id"])
        action = job["action"]
        drill_id = drill["id"]
        metadata = self._metadata(drill)
        result = result or {}
        if status == "failed":
            self.db.log_event(
                drill_id=drill_id,
                kind=f"job_{action}_failed",
                message=f"{action} failed: {error}",
                now=now,
                data={"job_id": job_id},
            )
            if action in (
                "stage",
                "cutover",
                "rollback",
                "shadow_start",
                "shadow_cleanup",
            ):
                failed_step = ""
                match = re.search(r"failed at ([^:\n]+):", error)
                if match:
                    failed_step = match.group(1).strip()
                detail = error.strip()[-1200:]
                self._notify(
                    f"❌ <b>{html.escape(action)} FAILED</b>\n"
                    f"Drill: <code>{html.escape(drill_id)}</code>\n"
                    + (
                        f"Paso: <code>{html.escape(failed_step)}</code>\n"
                        if failed_step
                        else ""
                    )
                    + f"\n<pre>{html.escape(detail)}</pre>"
                )
            if action == "stage":
                self._transition(drill_id, "FAILED", now, reason=error[:500])
            elif action in ("cutover", "verify_ingress"):
                self._start_rollback(
                    drill, result="fail", reason=error or f"{action} failed", now=now
                )
            elif action == "rollback":
                self._transition(drill_id, "FAILED_SAFE", now, reason=error[:500])
            elif action == "shadow_start":
                return self._start_shadow_cleanup(
                    drill,
                    result="fail",
                    reason=error or "shadow start failed",
                    now=now,
                )
            elif action == "shadow_cleanup":
                self._transition(drill_id, "FAILED_SAFE", now, reason=error[:500])
            elif action == "start_source":
                self._transition(drill_id, "FAILED_SAFE", now, reason=error[:500])
            elif action == "recover":
                self._transition(drill_id, "FAILED_SAFE", now, reason=error[:500])
            return self._get_drill(drill_id)

        if action == "stage":
            updated = self._transition(
                drill_id, "STAGED", now, staged_at=now.isoformat()
            )
            self._notify(
                f"✅ <b>Staging completado</b>\nDrill: <code>{drill_id}</code>\n"
                "Target restaurado y smoke tests OK.\n\n"
                f"🧪 Shadow DR (sin parar RedServer):\n"
                f"<code>/dr shadow {drill_id} SHADOW</code>\n\n"
                f"✂️ Cutover completo (opcional):\n"
                f"<code>/dr cutover {drill_id} CUTOVER</code>",
                {
                    "inline_keyboard": [
                        [
                            {
                                "text": "🧪 Shadow validate",
                                "callback_data": f"dr:shadow:{drill_id}",
                            },
                            {
                                "text": "✂️ Preparar cutover",
                                "callback_data": f"dr:cutover:{drill_id}",
                            },
                        ]
                    ]
                },
            )
            return updated
        if action == "shadow_start":
            services = result.get("services") or metadata.get("validation_services") or []
            deadline = now + timedelta(hours=self.config.validation_window_hours)
            updated = self._transition(
                drill_id,
                "AWAITING_SHADOW_VALIDATION",
                now,
                validation_started_at=now.isoformat(),
            )
            self._update_metadata(
                drill_id,
                mode="shadow",
                validation_services=services,
                validation_deadline=deadline.isoformat(),
                shadow_hosts=result.get("hosts") or [],
                shadow_target_ip=str(result.get("target_ip") or ""),
                snapshot_at=result.get("snapshot_at") or "",
            )
            self._notify_validation(drill_id, services, deadline, shadow=True)
            return self._get_drill(drill_id)
        if action == "shadow_cleanup":
            if result.get("source_healthy") is False:
                return self._transition(
                    drill_id,
                    "FAILED_SAFE",
                    now,
                    reason="source unhealthy after shadow cleanup",
                )
            result_value = str(drill.get("result") or "fail")
            fields: dict[str, Any] = {
                "status": "COMPLETED",
                "completed_at": now.isoformat(),
                "source_healthy_at": now.isoformat(),
            }
            updated = self.db.update_drill(drill_id, **fields)
            if result_value == "pass":
                self.db.set_setting("last_successful_drill_at", now.isoformat())
                self.db.set_setting("snoozed_until", "")
            self._notify(
                f"🏁 <b>Shadow DR completado</b>\n"
                f"Resultado: <b>{html.escape(result_value)}</b>\n"
                "RedServer nunca se detuvo; alias dr-* y DNS temporal retirados."
            )
            return updated  # type: ignore[return-value]
        if action == "cutover":
            deadline = now + timedelta(
                minutes=self.config.router_confirm_timeout_minutes
            )
            updated = self._transition(drill_id, "AWAITING_ROUTER", now)
            self._update_metadata(
                drill_id,
                router_deadline=deadline.isoformat(),
                router_direction="TARGET",
                snapshot_at=result.get("snapshot_at") or "",
            )
            self._notify(
                f"🛣️ <b>Cambia el DNAT del router</b>\n"
                f"Puertos 80/443 → target.\n"
                f"Cuando esté hecho:\n<code>/dr router {drill_id} TARGET</code>\n\n"
                f"Timeout: {self.config.router_confirm_timeout_minutes} min → rollback automático.",
                {
                    "inline_keyboard": [
                        [
                            {
                                "text": "✅ DNAT cambiado",
                                "callback_data": f"dr:router:{drill_id}:TARGET",
                            }
                        ]
                    ]
                },
            )
            return updated
        if action == "verify_ingress":
            services = result.get("services") or metadata.get("validation_services") or []
            deadline = now + timedelta(hours=self.config.validation_window_hours)
            self._update_metadata(
                drill_id,
                validation_services=services,
                validation_deadline=deadline.isoformat(),
            )
            cutover_at = _parse_iso(str(drill.get("cutover_at") or ""), self.config.tz)
            snapshot_at = _parse_iso(
                str(metadata.get("snapshot_at") or result.get("snapshot_at") or ""),
                self.config.tz,
            )
            rto_seconds = (
                (now - cutover_at).total_seconds() if cutover_at else None
            )
            rpo_seconds = (
                (cutover_at - snapshot_at).total_seconds()
                if cutover_at and snapshot_at
                else None
            )
            updated = self.db.update_drill(
                drill_id,
                status="AWAITING_VALIDATION",
                validation_started_at=now.isoformat(),
                rto_seconds=rto_seconds,
                rpo_seconds=rpo_seconds,
            )
            self._notify_validation(drill_id, services, deadline)
            return updated  # type: ignore[return-value]
        if action == "rollback":
            deadline = now + timedelta(
                minutes=self.config.router_confirm_timeout_minutes
            )
            updated = self._transition(drill_id, "AWAITING_ROUTER_BACK", now)
            self._update_metadata(
                drill_id,
                router_deadline=deadline.isoformat(),
                router_direction="SOURCE",
            )
            self._notify(
                f"🛣️ <b>Devuelve el DNAT a RedServer</b>\n"
                f"Cuando esté hecho:\n<code>/dr router {drill_id} SOURCE</code>",
                {
                    "inline_keyboard": [
                        [
                            {
                                "text": "✅ DNAT devuelto",
                                "callback_data": f"dr:router:{drill_id}:SOURCE",
                            }
                        ]
                    ]
                },
            )
            return updated
        if action == "start_source":
            healthy = bool(result.get("source_healthy", True))
            if not healthy:
                updated = self._transition(
                    drill_id, "FAILED_SAFE", now, reason="source unhealthy"
                )
                self._notify(
                    f"🚨 <b>FAILED_SAFE</b>\nDrill: <code>{drill_id}</code>\n"
                    "RedServer no está sano. Target y VM se conservan."
                )
                return updated
            result_value = str(drill.get("result") or "fail")
            fields: dict[str, Any] = {
                "status": "COMPLETED",
                "completed_at": now.isoformat(),
                "source_healthy_at": now.isoformat(),
            }
            if result.get("rto_seconds") is not None:
                fields["rto_seconds"] = result["rto_seconds"]
            if result.get("rpo_seconds") is not None:
                fields["rpo_seconds"] = result["rpo_seconds"]
            updated = self.db.update_drill(drill_id, **fields)
            if result_value == "pass":
                self.db.set_setting("last_successful_drill_at", now.isoformat())
                self.db.set_setting("snoozed_until", "")
            self._notify(
                f"🏁 <b>Drill completado</b>\n"
                f"Resultado: <b>{result_value}</b>\n"
                f"RedServer sano y servicio restaurado."
            )
            return updated  # type: ignore[return-value]
        if action == "recover":
            updated = self._transition(
                drill_id, "RECOVERED", now, completed_at=now.isoformat()
            )
            self._notify(
                f"🚨 <b>Recuperación completada</b>\nDrill: <code>{drill_id}</code>"
            )
            return updated
        raise ConflictError(f"unsupported action {action}")

    def _notify_validation(
        self,
        drill_id: str,
        services: list[dict[str, Any]],
        deadline: datetime,
        *,
        shadow: bool = False,
    ) -> None:
        title = (
            "🧪 <b>Validación humana Shadow DR</b>"
            if shadow
            else "🧪 <b>Validación humana</b>"
        )
        lines = [
            f"{title} · <code>{drill_id}</code>",
            f"Ventana hasta: <b>{_format_local(deadline, self.config.tz)}</b>",
            "",
        ]
        for item in services:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name") or "")
            label = str(item.get("display") or name)
            mandatory = "obligatorio" if item.get("mandatory", True) else "opcional"
            line = f"• <b>{label}</b> ({name}, {mandatory})"
            if item.get("url"):
                line += f" · {html.escape(str(item.get('url')))}"
            lines.append(line)
        lines.append("")
        lines.append(
            "Marca cada servicio con los botones o con "
            f"<code>/dr check {drill_id} &lt;servicio&gt; pass|fail</code>."
        )
        if shadow:
            lines.append("RedServer sigue online; no hay cambio de router.")
        self._notify(
            "\n".join(lines),
            {
                "inline_keyboard": [
                    [
                        {
                            "text": "✅ Pass all",
                            "callback_data": f"dr:pass:{drill_id}",
                        },
                        {
                            "text": "❌ Fail drill",
                            "callback_data": f"dr:fail:{drill_id}",
                        },
                    ],
                    [
                        {
                            "text": "🛑 Abort",
                            "callback_data": f"dr:abort:{drill_id}",
                        }
                    ],
                ]
            },
        )
        for index, item in enumerate(services):
            if not isinstance(item, dict):
                continue
            name = str(item.get("name") or "")
            if not name:
                continue
            self._notify(
                f"Servicio <b>{item.get('display') or name}</b>",
                {
                    "inline_keyboard": [
                        [
                            {
                                "text": "✅ Pass",
                                "callback_data": f"dr:check:{drill_id}:{index}:pass",
                            },
                            {
                                "text": "❌ Fail",
                                "callback_data": f"dr:check:{drill_id}:{index}:fail",
                            },
                        ]
                    ]
                },
            )

    def tick_lifecycle(self, now: datetime | None = None) -> list[str]:
        now = now or datetime.now(self.config.tz)
        active = self.db.active_drill()
        if not active:
            return []
        metadata = self._metadata(active)
        status = active["status"]
        events: list[str] = []
        if status in ("AWAITING_ROUTER", "AWAITING_ROUTER_BACK"):
            deadline = _parse_iso(str(metadata.get("router_deadline") or ""), self.config.tz)
            if deadline and now >= deadline:
                if status == "AWAITING_ROUTER":
                    self._start_rollback(
                        active,
                        result="fail",
                        reason="router confirmation timeout",
                        now=now,
                    )
                    events.append("router_timeout_rollback")
                else:
                    self._transition(
                        active["id"],
                        "FAILED_SAFE",
                        now,
                        reason="router rollback confirmation timeout",
                    )
                    self._notify(
                        f"🚨 <b>FAILED_SAFE</b>\nNo se confirmó el DNAT de vuelta. "
                        "RedServer no se arranca y la VM se conserva."
                    )
                    events.append("router_back_timeout_failed_safe")
        elif status == "AWAITING_SHADOW_VALIDATION":
            deadline = _parse_iso(
                str(metadata.get("validation_deadline") or ""), self.config.tz
            )
            if deadline and now >= deadline:
                self._start_shadow_cleanup(
                    active,
                    result="timeout",
                    reason="shadow validation window expired",
                    now=now,
                )
                events.append("shadow_validation_timeout_cleanup")
        elif status == "AWAITING_VALIDATION":
            deadline = _parse_iso(
                str(metadata.get("validation_deadline") or ""), self.config.tz
            )
            if deadline and now >= deadline:
                self._start_rollback(
                    active,
                    result="timeout",
                    reason="validation window expired",
                    now=now,
                )
                events.append("validation_timeout_rollback")
        return events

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
        if drill["status"] not in (
            "AWAITING_APPROVAL",
            "APPROVED",
            "STAGING",
            "FAILED_SAFE",
            "AWAITING_ROUTER_BACK",
        ):
            raise ConflictError(
                f"drill {drill_id} is {drill['status']} and cannot be cancelled"
            )
        cancelled_jobs = 0
        if drill["status"] in ("STAGING", "FAILED_SAFE", "AWAITING_ROUTER_BACK"):
            cancelled_jobs = self.db.cancel_jobs(
                drill_id,
                reason=reason.strip() or "staging cancelled by operator",
                now=now,
            )
        updated = self.db.update_drill(
            drill_id,
            status="CANCELLED",
            reason=reason.strip()[:500],
            completed_at=now.isoformat(),
        )
        self.db.log_event(
            drill_id=drill_id,
            kind="cancelled",
            message=(
                f"Drill cancelled. Reason: {reason.strip() or 'not provided'}; "
                f"jobs cancelled: {cancelled_jobs}"
            ),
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
    # Executor queue helpers
    # ------------------------------------------------------------------
    def executor_heartbeat(
        self, executor_id: str, now: datetime | None = None
    ) -> dict[str, Any]:
        now = now or datetime.now(self.config.tz)
        executor_id = str(executor_id or "").strip()
        if not executor_id:
            raise ValidationError("executor_id is required")
        self.db.set_setting("executor_id", executor_id)
        self.db.set_setting("executor_last_seen", now.isoformat())
        return {"executor_id": executor_id, "last_seen": now.isoformat()}

    def claim_executor_job(
        self, executor_id: str, now: datetime | None = None
    ) -> dict[str, Any] | None:
        now = now or datetime.now(self.config.tz)
        self.executor_heartbeat(executor_id, now)
        return self.db.claim_job(executor_id=executor_id, now=now)

    def executor_job_event(
        self,
        job_id: str,
        *,
        executor_id: str,
        message: str,
        now: datetime | None = None,
    ) -> None:
        now = now or datetime.now(self.config.tz)
        job = self.db.get_job(job_id)
        if not job:
            raise NotFoundError(f"job {job_id!r} not found")
        if job["executor_id"] and job["executor_id"] != executor_id:
            raise ConflictError("job is owned by another executor")
        self.db.heartbeat_job(job_id, executor_id=executor_id, now=now)
        self.db.log_event(
            drill_id=job["drill_id"],
            kind=f"job_{job['action']}_event",
            message=message[:1000],
            now=now,
            data={"job_id": job_id},
        )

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
            "staging": "🧱",
            "staged": "🟡",
            "cutting_over": "✂️",
            "awaiting_router": "🛣️",
            "verifying_ingress": "🔎",
            "awaiting_validation": "🧪",
            "shadow_starting": "🧪",
            "awaiting_shadow_validation": "🧪",
            "shadow_cleaning": "🧹",
            "rolling_back": "↩️",
            "awaiting_router_back": "🛣️",
            "verifying_source": "🔎",
            "completed": "🏁",
            "failed": "❌",
            "failed_safe": "🚨",
            "recovering": "🚨",
            "recovered": "✅",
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
            "\n<i>No drill starts automatically. Destructive actions require typed confirmation.</i>"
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
            f"<code>/dr approve {drill['id']} {drill['node']}</code>\n\n"
            "<i>Approval queues isolated staging. Shadow DR and full cutover "
            "remain separate explicit steps.</i>"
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
