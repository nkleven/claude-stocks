"""Model registry persistence: models, their events and comparisons."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session, defer

from backend.database.models import MLModel, MLModelComparison, MLModelEvent


class ModelRepository:
    def __init__(self, session: Session):
        self.s = session

    def add(self, model: MLModel) -> MLModel:
        self.s.add(model)
        self.s.flush()
        return model

    def get(self, model_id: int, *, with_artifact: bool = False) -> MLModel | None:
        q = select(MLModel).where(MLModel.id == model_id)
        if not with_artifact:
            q = q.options(defer(MLModel.artifact))
        return self.s.scalar(q)

    def lock_family(self, name: str) -> list[MLModel]:
        """Lock every version of a family (serializes promotions and rollbacks)."""
        q = (
            select(MLModel)
            .where(MLModel.name == name)
            .options(defer(MLModel.artifact))
            .order_by(MLModel.id)
            .with_for_update()
        )
        return list(self.s.scalars(q))

    def next_version(self, name: str) -> int:
        current = self.s.scalar(select(func.max(MLModel.version)).where(MLModel.name == name))
        return int(current or 0) + 1

    def production(self, name: str) -> MLModel | None:
        return self.s.scalar(
            select(MLModel)
            .where(MLModel.name == name, MLModel.status == "production")
            .options(defer(MLModel.artifact))
        )

    def production_all(self) -> list[MLModel]:
        return list(
            self.s.scalars(
                select(MLModel)
                .where(MLModel.status == "production")
                .options(defer(MLModel.artifact))
                .order_by(MLModel.name)
            )
        )

    def list(
        self,
        *,
        name: str | None = None,
        status: str | None = None,
        target: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[MLModel]:
        q = select(MLModel).options(defer(MLModel.artifact))
        if name is not None:
            q = q.where(MLModel.name == name)
        if status is not None:
            q = q.where(MLModel.status == status)
        if target is not None:
            q = q.where(MLModel.target == target)
        q = q.order_by(MLModel.id.desc()).limit(limit).offset(offset)
        return list(self.s.scalars(q))


class ModelEventRepository:
    def __init__(self, session: Session):
        self.s = session

    def add(
        self,
        model_id: int,
        action: str,
        from_status: str | None,
        to_status: str,
        actor: str,
        ts: datetime,
        reason: str | None = None,
        details: dict[str, Any] | None = None,
    ) -> MLModelEvent:
        event = MLModelEvent(
            model_id=model_id,
            action=action,
            from_status=from_status,
            to_status=to_status,
            actor=actor,
            reason=reason,
            details=details or {},
            ts=ts,
        )
        self.s.add(event)
        self.s.flush()
        return event

    def list(self, model_id: int) -> Sequence[MLModelEvent]:
        return list(
            self.s.scalars(
                select(MLModelEvent)
                .where(MLModelEvent.model_id == model_id)
                .order_by(MLModelEvent.id)
            )
        )


class ComparisonRepository:
    def __init__(self, session: Session):
        self.s = session

    def add(self, comparison: MLModelComparison) -> MLModelComparison:
        self.s.add(comparison)
        self.s.flush()
        return comparison

    def get(self, comparison_id: int) -> MLModelComparison | None:
        return self.s.get(MLModelComparison, comparison_id)

    def latest(self, challenger_id: int, champion_id: int | None) -> MLModelComparison | None:
        q = select(MLModelComparison).where(MLModelComparison.challenger_id == challenger_id)
        if champion_id is None:
            q = q.where(MLModelComparison.champion_id.is_(None))
        else:
            q = q.where(MLModelComparison.champion_id == champion_id)
        return self.s.scalar(q.order_by(MLModelComparison.id.desc()).limit(1))

    def list(self, challenger_id: int) -> list[MLModelComparison]:
        return list(
            self.s.scalars(
                select(MLModelComparison)
                .where(MLModelComparison.challenger_id == challenger_id)
                .order_by(MLModelComparison.id.desc())
            )
        )
