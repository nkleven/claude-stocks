"""Non-secret change detection for authenticated streams, from stored records only."""

from datetime import datetime

from sqlalchemy import func, select

from backend.core.provenance import document_fingerprint
from backend.database.models import (
    AccountSnapshot,
    AutopilotState,
    Notification,
    Order,
    PaperRun,
    PaperSettingsVersion,
    PlatformSecret,
    PriceBar,
    Reconciliation,
    RiskState,
    SetupState,
    WorkerRun,
)
from backend.database.session import Database


def event_revision(db: Database, mode: str, minute: datetime | None = None) -> str:
    with db.session() as s:
        values = []
        for model, updated in (
            (AccountSnapshot, AccountSnapshot.ts),
            (Order, Order.updated_at),
            (Notification, Notification.sent_at),
            (Reconciliation, Reconciliation.finished_at),
            (WorkerRun, WorkerRun.finished_at),
        ):
            columns = [func.count(), func.max(model.id), func.max(updated)]
            if model is Order:
                columns.append(func.sum(Order.filled_qty))
            if model is WorkerRun:
                columns.append(func.count().filter(WorkerRun.status == "running"))
            values.append(tuple(s.execute(select(*columns).where(model.mode == mode)).one()))
        values.extend(
            [
                [
                    tuple(row)
                    for row in s.execute(
                        select(
                            AutopilotState.state,
                            AutopilotState.desired_state,
                            AutopilotState.reason,
                            AutopilotState.updated_at,
                        )
                    )
                ],
                [
                    tuple(row)
                    for row in s.execute(
                        select(PlatformSecret.name, PlatformSecret.version).order_by(
                            PlatformSecret.name
                        )
                    )
                ],
                [
                    tuple(row)
                    for row in s.execute(select(SetupState.version, SetupState.completed_at))
                ],
                [
                    tuple(row)
                    for row in s.execute(
                        select(RiskState.kill_switch, RiskState.halted, RiskState.updated_at)
                    )
                ],
                [
                    tuple(row)
                    for row in s.execute(
                        select(PaperRun.id, PaperRun.ended_at).order_by(PaperRun.id)
                    )
                ],
                s.scalar(select(func.max(PaperSettingsVersion.id))),
                s.scalar(select(func.max(PriceBar.ingested_at))),
            ]
        )
        return document_fingerprint([minute, *values])
