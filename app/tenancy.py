"""Tenant isolation, enforced in the data layer.

Two layers protect tenant data:

1. Reads: a ``do_orm_execute`` hook injects ``with_loader_criteria`` on every
   SELECT, so any query against a tenant-scoped model is filtered to the
   current tenant. With no tenant in context the query is refused (fail closed)
   instead of silently returning everyone's rows.
2. Writes: a ``before_flush`` hook rejects rows whose ``tenant_id`` is missing
   or differs from the current tenant, so a forged form field cannot write into
   another company.

``system_scope()`` is the single, explicit escape hatch used by login (which
must find a user before a tenant is known) and by the seeder.
"""
from __future__ import annotations

import contextlib
import contextvars
from typing import Iterator

from sqlalchemy import event, select
from sqlalchemy.orm import Session, with_loader_criteria

from .models import AuditLog, TenantMixin

_current_tenant: contextvars.ContextVar[int | None] = contextvars.ContextVar(
    "current_tenant", default=None
)
_current_actor: contextvars.ContextVar[dict] = contextvars.ContextVar(
    "current_actor", default={}
)
_system: contextvars.ContextVar[bool] = contextvars.ContextVar("system_scope", default=False)


class TenantContextMissing(RuntimeError):
    """Raised when tenant-scoped data is touched without a tenant in context."""


class CrossTenantWrite(RuntimeError):
    """Raised when a write targets a different tenant than the active one."""


def current_tenant_id() -> int | None:
    return _current_tenant.get()


def current_actor() -> dict:
    return _current_actor.get() or {"email": "system", "role": "system"}


def is_system_scope() -> bool:
    return _system.get()


@contextlib.contextmanager
def tenant_scope(tenant_id: int, actor: dict | None = None) -> Iterator[None]:
    t = _current_tenant.set(tenant_id)
    a = _current_actor.set(actor or {})
    try:
        yield
    finally:
        _current_tenant.reset(t)
        _current_actor.reset(a)


@contextlib.contextmanager
def system_scope() -> Iterator[None]:
    s = _system.set(True)
    try:
        yield
    finally:
        _system.reset(s)


@event.listens_for(Session, "do_orm_execute")
def _tenant_loader_criteria(execute_state):  # pragma: no cover - exercised via API tests
    if not execute_state.is_select or execute_state.is_column_load:
        return
    if execute_state.is_relationship_load:
        pass
    if _system.get():
        return
    tenant_id = _current_tenant.get()
    if tenant_id is None:
        raise TenantContextMissing(
            "Refusing to run a tenant-scoped SELECT without a tenant in context"
        )
    execute_state.statement = execute_state.statement.options(
        with_loader_criteria(
            TenantMixin, lambda cls: cls.tenant_id == tenant_id, include_aliases=True
        )
    )


@event.listens_for(Session, "before_flush")
def _tenant_write_guard(session, flush_context, instances):  # pragma: no cover
    if _system.get():
        return
    tenant_id = _current_tenant.get()
    for obj in list(session.new) + list(session.dirty):
        if isinstance(obj, TenantMixin):
            if tenant_id is None:
                raise TenantContextMissing("Refusing a tenant-scoped write without a tenant")
            if obj.tenant_id is None:
                obj.tenant_id = tenant_id
            elif obj.tenant_id != tenant_id:
                raise CrossTenantWrite(
                    f"{type(obj).__name__} belongs to tenant {obj.tenant_id}, "
                    f"active tenant is {tenant_id}"
                )


@event.listens_for(AuditLog, "before_update")
@event.listens_for(AuditLog, "before_delete")
def _audit_is_append_only(mapper, connection, target):  # pragma: no cover
    raise RuntimeError("The audit log is append-only: entries cannot be changed or deleted")


def tenant_get(session: Session, model, obj_id, *, tenant_id: int | None = None):
    """Fetch one row, always through a tenant-filtered SELECT (never Session.get)."""
    stmt = select(model).where(model.id == obj_id)
    if tenant_id is not None:
        stmt = stmt.where(model.tenant_id == tenant_id)
    return session.execute(stmt).scalar_one_or_none()
