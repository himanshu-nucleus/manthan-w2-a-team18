"""Approval-queue metrics for the SRE dashboard and alerts, read live on every scrape.

Exported on ``GET /metrics`` next to the HTTP metrics in ``app.observability``:

* ``expenseflow_pending_approvals{approver_role}`` - queue size: approval steps waiting
  on an approver right now.
* ``expenseflow_oldest_pending_approval_age_seconds{approver_role}`` - approval age: how
  long the oldest of those steps has been waiting since it became that approver's turn
  (the previous step's approval, or the submit for step 1). 0 when the queue is empty.
* ``expenseflow_approval_metrics_up`` - 1 when the numbers above were read, 0 when the
  database could not be queried (the other two are then omitted, not reported as 0).

"Waiting" uses the same rule as the approvals queue (``approvals.pending_for``): a
PENDING step of the claim's current round, on a claim that is PENDING_APPROVAL. Every
approver role is always exported, so alerts and dashboards see a series even at 0.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime

from prometheus_client.core import REGISTRY, GaugeMetricFamily, Metric
from prometheus_client.registry import Collector
from sqlalchemy import and_, select
from sqlalchemy.orm import Session, aliased

from app.models import ApprovalStep, Claim, ClaimStatus, StepStatus
from app.services.chain import APPROVER_ROLES

logger = logging.getLogger(__name__)

SessionFactory = Callable[[], Iterator[Session]]


def _as_utc(moment: datetime) -> datetime:
    """SQLite returns naive timestamps (stored as UTC); PostgreSQL returns aware ones."""
    return moment.replace(tzinfo=UTC) if moment.tzinfo is None else moment


def queue_snapshot(db: Session, now: datetime | None = None) -> dict[str, tuple[int, float]]:
    """``{approver_role: (pending steps, oldest wait in seconds)}`` for every approver role."""
    now = now or datetime.now(UTC)
    previous = aliased(ApprovalStep)
    rows = db.execute(
        select(ApprovalStep.approver_role, ApprovalStep.created_at, previous.acted_at)
        .join(Claim, Claim.id == ApprovalStep.claim_id)
        .outerjoin(
            previous,
            and_(
                previous.claim_id == ApprovalStep.claim_id,
                previous.round == ApprovalStep.round,
                previous.step_order == ApprovalStep.step_order - 1,
            ),
        )
        .where(
            ApprovalStep.status == StepStatus.PENDING.value,
            ApprovalStep.round == Claim.submission_round,
            Claim.status == ClaimStatus.PENDING_APPROVAL.value,
        )
    ).all()

    snapshot = {role.value: (0, 0.0) for role in APPROVER_ROLES}
    for role, created_at, previous_acted_at in rows:
        pending_since = _as_utc(previous_acted_at or created_at)
        age = max((now - pending_since).total_seconds(), 0.0)
        count, oldest = snapshot.get(role, (0, 0.0))
        snapshot[role] = (count + 1, max(oldest, age))
    return snapshot


class ApprovalQueueCollector(Collector):
    """Reads the queue at scrape time, so the numbers are never stale."""

    def __init__(self) -> None:
        self.session_factory: SessionFactory | None = None

    def describe(self) -> Iterable[Metric]:
        # Declared up front so registration does not run a database query.
        return [
            GaugeMetricFamily("expenseflow_pending_approvals", "", labels=["approver_role"]),
            GaugeMetricFamily(
                "expenseflow_oldest_pending_approval_age_seconds", "", labels=["approver_role"]
            ),
            GaugeMetricFamily("expenseflow_approval_metrics_up", ""),
        ]

    def collect(self) -> Iterable[Metric]:
        up = GaugeMetricFamily(
            "expenseflow_approval_metrics_up",
            "1 if the approval-queue metrics were read from the database, 0 if not.",
        )
        snapshot = None
        if self.session_factory is not None:
            try:
                with contextmanager(self.session_factory)() as db:
                    snapshot = queue_snapshot(db)
            except Exception as exc:  # never break the scrape; report it instead
                logger.warning("Approval-queue metrics unavailable: %s", exc.__class__.__name__)
        up.add_metric([], 1 if snapshot is not None else 0)
        yield up
        if snapshot is None:
            return

        pending = GaugeMetricFamily(
            "expenseflow_pending_approvals",
            "Approval steps waiting on an approver now (queue size).",
            labels=["approver_role"],
        )
        oldest = GaugeMetricFamily(
            "expenseflow_oldest_pending_approval_age_seconds",
            "Seconds the oldest waiting approval step has waited since it became that "
            "approver's turn; 0 when the queue is empty.",
            labels=["approver_role"],
        )
        for role, (count, age) in sorted(snapshot.items()):
            pending.add_metric([role], count)
            oldest.add_metric([role], round(age, 3))
        yield pending
        yield oldest


# One collector for the process; the app points it at its session factory at startup.
COLLECTOR = ApprovalQueueCollector()
REGISTRY.register(COLLECTOR)


def use_session_factory(factory: SessionFactory) -> None:
    COLLECTOR.session_factory = factory
