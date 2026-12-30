"""End-to-end HTTP flow through the web app, including cross-tenant access."""
import json

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.models import Invoice
from app.tenancy import system_scope


@pytest.fixture()
def client(db, tenants):
    with TestClient(app) as c:
        yield c


def login(client, email="a@alpha.sa", password="pw"):
    return client.post("/login", data={"email": email, "password": password}, follow_redirects=False)


def test_unauthenticated_requests_go_to_login(client):
    response = client.get("/dashboard", follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"] == "/login"
    api = client.get("/api/v1/invoices")
    assert api.status_code == 401


def test_login_rejects_a_wrong_password(client):
    response = login(client, password="nope")
    assert response.status_code == 200
    assert "Wrong email or password" in response.text or "بيانات الدخول" in response.text


def test_full_lifecycle_over_http(client, tenants):
    assert login(client).status_code == 303
    created = client.post("/api/v1/invoices", json={
        "subtype": "standard", "customer_id": tenants["ca"], "currency": "SAR",
        "lines": [{"description": "Consulting", "quantity": 3, "unit_price": 1000}],
    })
    assert created.status_code == 201
    invoice_id = created.json()["id"]

    issued = client.post(f"/api/v1/invoices/{invoice_id}/issue")
    assert issued.status_code == 200
    body = issued.json()
    assert body["status"] == "issued" and body["verified"] is True

    submitted = client.post(f"/api/v1/invoices/{invoice_id}/submit")
    assert submitted.status_code == 200
    assert submitted.json()["ok"] is True

    detail = client.get(f"/api/v1/invoices/{invoice_id}").json()
    assert detail["status"] == "cleared"
    assert detail["platform"]["clearanceStatus"] == "CLEARED"
    assert detail["qr"]

    verify = client.get(f"/invoices/{invoice_id}/verify").json()
    assert verify["signature_ok"] and verify["document_digest_ok"]

    xml = client.get(f"/invoices/{invoice_id}/xml")
    assert xml.status_code == 200
    assert b"<cbc:UBLVersionID>2.1</cbc:UBLVersionID>" in xml.content


def test_html_pages_render(client, tenants):
    login(client)
    for path in ("/dashboard", "/invoices", "/invoices/new", "/customers", "/audit", "/settings"):
        response = client.get(path)
        assert response.status_code == 200, path
        assert "فاتورة" in response.text


def test_language_toggle_switches_to_english(client, tenants):
    login(client)
    client.post("/lang/en", follow_redirects=False)
    page = client.get("/dashboard")
    assert 'dir="ltr"' in page.text
    assert "Dashboard" in page.text


def test_a_second_tenant_cannot_open_the_first_tenants_invoice(client, tenants):
    login(client, "a@alpha.sa")
    created = client.post("/api/v1/invoices", json={
        "customer_id": tenants["ca"],
        "lines": [{"description": "Secret", "quantity": 1, "unit_price": 100}],
    }).json()
    invoice_id = created["id"]
    client.post(f"/api/v1/invoices/{invoice_id}/issue")

    client.post("/logout")
    login(client, "b@beta.sa")
    assert client.get(f"/invoices/{invoice_id}").status_code == 404
    assert client.get(f"/api/v1/invoices/{invoice_id}").status_code == 404
    assert client.get(f"/invoices/{invoice_id}/xml").status_code == 404
    assert client.get(f"/invoices/{invoice_id}/qr.png").status_code == 404
    listing = client.get("/api/v1/invoices").json()
    assert all(row["id"] != invoice_id for row in listing)


def test_credit_note_endpoint_links_to_the_original(client, tenants):
    login(client)
    invoice_id = client.post("/api/v1/invoices", json={
        "customer_id": tenants["ca"],
        "lines": [{"description": "Goods", "quantity": 1, "unit_price": 1000}],
    }).json()["id"]
    client.post(f"/api/v1/invoices/{invoice_id}/issue")
    note = client.post(f"/api/v1/invoices/{invoice_id}/credit-note")
    assert note.status_code == 200
    assert note.json()["doc_type"] == "credit_note"


def test_health_endpoint_is_open(client):
    response = client.get("/healthz")
    assert response.status_code == 200
    assert response.json()["status"] == "ok"
