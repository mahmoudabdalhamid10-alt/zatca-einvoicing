"""Append-only audit trail.

Every state change writes one row: who, when, what changed, before and after.
The model blocks updates and deletes at the ORM level, so the trail cannot be
rewritten through the application.
"""
from __future__ import annotations

import json
from typing import Any

from sqlalchemy.orm import Session

from ..models import AuditLog
from ..tenancy import current_actor, current_tenant_id


def _dump(value: Any) -> str | None:
    if value is None:
        return None
    return json.dumps(value, ensure_ascii=False, default=str, sort_keys=True)


def record(
    session: Session,
    *,
    action: str,
    entity_type: str = "",
    entity_id: str | int = "",
    summary: str = "",
    before: dict | None = None,
    after: dict | None = None,
    actor: dict | None = None,
    ip: str = "",
    user_agent: str = "",
    request_id: str = "",
    tenant_id: int | None = None,
) -> AuditLog:
    actor = actor or current_actor()
    entry = AuditLog(
        tenant_id=tenant_id or current_tenant_id(),
        actor=actor.get("email", "system"),
        actor_role=actor.get("role", "system"),
        action=action,
        entity_type=entity_type,
        entity_id=str(entity_id),
        summary=summary[:400],
        before_json=_dump(before),
        after_json=_dump(after),
        ip=ip[:64],
        user_agent=user_agent[:300],
        request_id=request_id[:40],
    )
    session.add(entry)
    return entry


def timeline(session: Session, entity_type: str, entity_id: str | int, limit: int = 100) -> list[AuditLog]:
    from sqlalchemy import select

    return list(
        session.execute(
            select(AuditLog)
            .where(AuditLog.entity_type == entity_type, AuditLog.entity_id == str(entity_id))
            .order_by(AuditLog.created_at.desc(), AuditLog.id.desc())
            .limit(limit)
        ).scalars()
    )
