"""Approval-queue metrics: queue size and approval age per approver role, on /metrics."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.approval_metrics import ApprovalQueueCollector, queue_snapshot
from app.models import ApprovalStep, Role, StepStatus, User
from app.services import attachments
from tests.helpers import API, add_user, line, login, submit_claim


@pytest.fixture(autouse=True)
def upload_to_tmp(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(attachments, "upload_root", lambda: tmp_path)


@pytest.fixture
def org(db_session: Session) -> dict[str, User]:
    head = add_user(db_session, "head", Role.FINANCE_HEAD)
    add_user(db_session, "auditor", Role.FINANCE_AUDITOR, manager=head)
    manager = add_user(db_session, "manager", Role.LINE_MANAGER, manager=head)
    return {"manager": manager, "emp": add_user(db_session, "emp", Role.EMPLOYEE, manager=manager)}


def submit(client: TestClient, lines: list[dict[str, Any]]) -> dict[str, Any]:
    response = submit_claim(client, login(client, "emp"), lines)
    assert response.status_code == 200, response.text
    return response.json()


def steps(db: Session, claim_id: int) -> list[ApprovalStep]:
    return list(
        db.scalars(
            select(ApprovalStep)
            .where(ApprovalStep.claim_id == claim_id)
            .order_by(ApprovalStep.step_order)
        )
    )


def metric_lines(client: TestClient, name: str) -> dict[str, float]:
    """``{label set: value}`` for one metric name from the /metrics text."""
    body = client.get("/metrics").text
    values = {}
    for row in body.splitlines():
        if row.startswith(name + "{") or row.startswith(name + " "):
            key, value = row.rsplit(" ", 1)
            values[key] = float(value)
    return values


def test_empty_queue_reports_zero_for_every_approver_role(db_session: Session) -> None:
    assert queue_snapshot(db_session) == {
        "line_manager": (0, 0.0),
        "finance_auditor": (0, 0.0),
        "finance_head": (0, 0.0),
    }


def test_a_claim_waiting_on_the_manager_counts_in_the_manager_queue(
    client: TestClient, db_session: Session, org: dict[str, User]
) -> None:
    claim = submit(client, [line("meal", "1600", receipt=True)])
    assert claim["status"] == "PENDING_APPROVAL"
    first = steps(db_session, claim["id"])[0]
    first.created_at = datetime.now(UTC) - timedelta(minutes=45)
    db_session.flush()

    snapshot = queue_snapshot(db_session)

    count, age = snapshot["line_manager"]
    assert count == 1
    assert age == pytest.approx(45 * 60, abs=5)
    assert snapshot["finance_auditor"] == (0, 0.0)


def test_approval_age_at_a_later_step_starts_when_the_previous_step_was_approved(
    client: TestClient, db_session: Session, org: dict[str, User]
) -> None:
    claim = submit(client, [line("other", "30000", receipt=True)])
    approved = client.post(
        f"{API}/claims/{claim['id']}/approve",
        json={"step_id": None, "comment": "ok"},
        headers=login(client, "manager"),
    )
    assert approved.status_code == 200, approved.text
    manager_step, auditor_step = steps(db_session, claim["id"])
    # Submitted three hours ago, approved by the manager ten minutes ago.
    auditor_step.created_at = datetime.now(UTC) - timedelta(hours=3)
    manager_step.acted_at = datetime.now(UTC) - timedelta(minutes=10)
    db_session.flush()

    snapshot = queue_snapshot(db_session)

    assert snapshot["line_manager"] == (0, 0.0)
    count, age = snapshot["finance_auditor"]
    assert count == 1
    assert age == pytest.approx(10 * 60, abs=5)


def test_claims_no_longer_waiting_are_not_counted(
    client: TestClient, db_session: Session, org: dict[str, User]
) -> None:
    claim = submit(client, [line("meal", "1600", receipt=True)])
    client.post(
        f"{API}/claims/{claim['id']}/approve",
        json={"step_id": None},
        headers=login(client, "manager"),
    )
    assert steps(db_session, claim["id"])[0].status == StepStatus.APPROVED.value

    assert queue_snapshot(db_session)["line_manager"] == (0, 0.0)


def test_metrics_endpoint_exports_queue_size_age_and_up(
    client: TestClient, db_session: Session, org: dict[str, User]
) -> None:
    submit(client, [line("meal", "1600", receipt=True)])

    pending = metric_lines(client, "expenseflow_pending_approvals")
    age = metric_lines(client, "expenseflow_oldest_pending_approval_age_seconds")
    up = metric_lines(client, "expenseflow_approval_metrics_up")

    assert pending['expenseflow_pending_approvals{approver_role="line_manager"}'] == 1
    assert pending['expenseflow_pending_approvals{approver_role="finance_head"}'] == 0
    assert set(age) == {
        f'expenseflow_oldest_pending_approval_age_seconds{{approver_role="{role}"}}'
        for role in ("line_manager", "finance_auditor", "finance_head")
    }
    assert up == {"expenseflow_approval_metrics_up": 1}


def test_a_database_failure_marks_the_metrics_down_without_breaking_the_scrape() -> None:
    def broken_factory() -> Iterator[Session]:
        raise RuntimeError("database unreachable")
        yield  # pragma: no cover

    collector = ApprovalQueueCollector()
    collector.session_factory = broken_factory

    families = {family.name: family for family in collector.collect()}

    assert set(families) == {"expenseflow_approval_metrics_up"}
    assert families["expenseflow_approval_metrics_up"].samples[0].value == 0


def test_postgresql_connections_time_out_after_three_seconds() -> None:
    from app.database import connect_args_for

    assert connect_args_for("postgresql+psycopg://u:p@db:5432/x") == {"connect_timeout": 3}
    assert connect_args_for("sqlite+pysqlite:///:memory:") == {}
