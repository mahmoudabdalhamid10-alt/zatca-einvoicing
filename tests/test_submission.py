"""Retry, backoff, idempotency and platform-response storage."""
import json

import pytest
from sqlalchemy import select

from app.models import SubmissionAttempt
from app.services import invoicing, zatca_client
from app.tenancy import tenant_scope
from tests.conftest import issue, make_invoice, submit


class SpyClient:
    """Wraps the simulator and records every call."""

    def __init__(self, fail_first=0, retryable=True, status=503):
        self.inner = zatca_client.SimulatorClient()
        self.fail_first = fail_first
        self.calls = []
        self.retryable = retryable
        self.status = status

    def submit(self, *, xml_bytes, invoice_hash, uuid, kind):
        self.calls.append({"hash": invoice_hash, "uuid": uuid, "kind": kind})
        if len(self.calls) <= self.fail_first:
            return zatca_client.SubmissionResult(
                ok=False, retryable=self.retryable, http_status=self.status,
                error="upstream unavailable", endpoint="spy", duration_ms=1,
            )
        return self.inner.submit(xml_bytes=xml_bytes, invoice_hash=invoice_hash, uuid=uuid, kind=kind)


def test_successful_submission_stores_the_platform_response(db, tenants):
    invoice = issue(db, make_invoice(db, tenants["a"], tenants["ca"]))
    result = submit(db, invoice, zatca_client.SimulatorClient())
    assert result["ok"]
    assert invoice.status == "cleared"
    assert invoice.platform_status == "CLEARED"
    payload = json.loads(invoice.platform_response)
    assert payload["clearanceStatus"] == "CLEARED"
    assert payload["validationResults"]["status"] == "PASS"
    with tenant_scope(tenants["a"], {"email": "t@x", "role": "owner"}):
        attempts = db.execute(select(SubmissionAttempt)).scalars().all()
    assert len(attempts) == 1 and attempts[0].outcome == "success"


def test_simplified_invoice_is_reported_not_cleared(db, tenants):
    invoice = issue(db, make_invoice(db, tenants["a"], tenants["ca"], subtype="simplified"))
    result = submit(db, invoice, zatca_client.SimulatorClient())
    assert result["ok"]
    assert invoice.status == "reported"
    assert json.loads(invoice.platform_response)["reportingStatus"] == "REPORTED"


def test_transient_failures_are_retried_with_exponential_backoff(db, tenants):
    invoice = issue(db, make_invoice(db, tenants["a"], tenants["ca"]))
    client = SpyClient(fail_first=2)
    slept = []
    result = submit(db, invoice, client, sleep=slept.append, max_attempts=4, base_delay=0.5)
    assert result["ok"]
    assert len(client.calls) == 3
    assert slept == [0.5, 1.0]
    with tenant_scope(tenants["a"], {"email": "t@x", "role": "owner"}):
        outcomes = [a.outcome for a in db.execute(
            select(SubmissionAttempt).order_by(SubmissionAttempt.attempt_no)).scalars()]
    assert outcomes == ["retry", "retry", "success"]
    assert invoice.status == "cleared"


def test_retries_stop_at_the_attempt_limit(db, tenants):
    invoice = issue(db, make_invoice(db, tenants["a"], tenants["ca"]))
    client = SpyClient(fail_first=10)
    result = submit(db, invoice, client, sleep=lambda _s: None, max_attempts=3, base_delay=0.1)
    assert not result["ok"]
    assert len(client.calls) == 3
    assert invoice.status == "rejected"
    assert invoice.submission_state == "failed"


def test_a_permanent_error_is_not_retried(db, tenants):
    invoice = issue(db, make_invoice(db, tenants["a"], tenants["ca"]))
    client = SpyClient(fail_first=10, retryable=False, status=400)
    result = submit(db, invoice, client, sleep=lambda _s: None, max_attempts=4)
    assert len(client.calls) == 1
    assert invoice.status == "rejected"


def test_every_attempt_uses_the_same_uuid_and_hash_and_one_idempotency_key(db, tenants):
    invoice = issue(db, make_invoice(db, tenants["a"], tenants["ca"]))
    client = SpyClient(fail_first=2)
    submit(db, invoice, client, sleep=lambda _s: None, max_attempts=4)
    assert len({c["uuid"] for c in client.calls}) == 1
    assert len({c["hash"] for c in client.calls}) == 1
    with tenant_scope(tenants["a"], {"email": "t@x", "role": "owner"}):
        keys = {a.idempotency_key for a in db.execute(select(SubmissionAttempt)).scalars()}
    assert len(keys) == 1


def test_resubmitting_an_accepted_invoice_does_not_call_the_platform_again(db, tenants):
    invoice = issue(db, make_invoice(db, tenants["a"], tenants["ca"]))
    first = submit(db, invoice, SpyClient())
    client = SpyClient()
    second = submit(db, invoice, client)
    assert first["ok"] and second["replayed"] is True
    assert client.calls == []
    assert invoice.status == "cleared"


def test_submission_requires_an_issued_invoice(db, tenants):
    invoice = make_invoice(db, tenants["a"], tenants["ca"])
    with pytest.raises(invoicing.InvoicingError):
        submit(db, invoice, SpyClient())


def test_simulator_rejects_a_tampered_document(db, tenants):
    invoice = issue(db, make_invoice(db, tenants["a"], tenants["ca"]))
    # change an amount without re-signing: the hash check must catch it
    import re
    with tenant_scope(tenants["a"], {"email": "t@x", "role": "owner"}):
        invoice.xml_body = re.sub(
            r'(<cbc:PayableAmount currencyID="SAR">)([\d.]+)', r"\g<1>1.00", invoice.xml_body
        )
        db.flush()
    result = submit(db, invoice, zatca_client.SimulatorClient())
    assert not result["ok"]
    assert invoice.status == "rejected"
    codes = [m["code"] for m in result["response"]["validationResults"]["errorMessages"]]
    assert "BR-KSA-26" in codes
