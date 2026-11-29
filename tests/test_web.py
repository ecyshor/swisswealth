from __future__ import annotations

from datetime import date

import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from app.models import Account, Person, Snapshot


@pytest.fixture()
def client(seeded):
    with TestClient(create_app()) as c:
        yield c


@pytest.mark.parametrize("path", ["/", "/history", "/accounts", "/import", "/settings", "/healthz"])
def test_pages_ok(client, seeded, path):
    assert client.get(path).status_code == 200
    assert client.get(path, params={"p": seeded["a"].id}).status_code == 200


def test_history_ranges_and_csv(client):
    for r in ("1y", "3y", "5y", "all"):
        assert client.get("/history", params={"range": r}).status_code == 200
    r = client.get("/history.csv")
    assert r.status_code == 200 and r.text.startswith("month,")
    assert client.get("/export/snapshots.csv").status_code == 200


def test_no_external_urls(client):
    for path in ("/", "/history", "/accounts", "/import", "/settings"):
        html = client.get(path).text
        assert "http://" not in html and "https://" not in html


def test_person_cookie(client, seeded):
    client.get("/", params={"p": seeded["b"].id})
    assert "Bob" in client.get("/").text.split("<h1>")[1][:20]


def test_upload_and_confirm_flow(client):
    csv = b"date,account,value,currency\n2024-03-31,Web,500,CHF\n"
    r = client.post("/import/upload", files=[("files", ("w.csv", csv, "text/csv"))])
    assert r.status_code == 200 and "Web" in r.text
    r = client.post("/import/1/confirm", data={"map_0": "new"})
    assert r.status_code == 200
    r2 = client.post("/import/upload", files=[("files", ("w.csv", csv, "text/csv"))])
    assert "Duplicate" in r2.text


def test_account_and_snapshot_crud(client, seeded, session):
    a, b = seeded["a"], seeded["b"]
    r = client.post("/accounts/save", data={"name": "New", "provider": "other", "pillar": "free", "currency": "CHF",
                                            f"own_{a.id}": "on", f"share_{a.id}": "60", f"own_{b.id}": "on",
                                            f"share_{b.id}": "40", "liquid": "on"}, follow_redirects=False)
    assert r.status_code == 303 and "Saved" in r.headers["location"]
    bad = client.post("/accounts/save", data={"name": "Bad", f"own_{a.id}": "on", f"share_{a.id}": "60"},
                      follow_redirects=False)
    assert "Error" in bad.headers["location"]
    acc = session.query(Account).filter_by(name="New").one()
    r = client.post(f"/accounts/{acc.id}/snapshot", data={"date": "2024-05-31", "value": "123.5", "currency": "CHF"})
    assert r.status_code == 200
    snap = session.query(Snapshot).filter_by(account_id=acc.id).one()
    assert snap.date == date(2024, 5, 31) and snap.source == "manual"
    client.post(f"/snapshots/{snap.id}/delete")
    assert session.query(Snapshot).filter_by(account_id=acc.id).count() == 0


def test_settings_ibkr_token_encrypted(client, seeded, session):
    pid = seeded["a"].id
    client.post(f"/settings/persons/{pid}/ibkr", data={"token": "tok123", "query_id": "42"})
    session.expire_all()
    p = session.get(Person, pid)
    assert p.ibkr_token_enc and "tok123" not in p.ibkr_token_enc and p.ibkr_query_id == "42"
    html = client.get("/settings").text
    assert "tok123" not in html and "configured" in html


def test_api_import_and_accounts(client, seeded, session):
    csv1 = b"date,account,value,currency\n2024-03-31,ApiAcc,500,CHF\n"
    files = [("files", ("a.csv", csv1, "text/csv"))]
    # unknown account and no person: left for review
    r = client.post("/api/import", files=files).json()["results"]
    assert [x["status"] for x in r] == ["needs_review"]
    assert client.post("/api/import", files=files, data={"person_id": "999"}).status_code == 400
    r = client.post("/api/import", files=files, data={"person_id": str(seeded["a"].id)}).json()["results"]
    assert r[0]["status"] == "imported"
    assert client.post("/api/import", files=files).json()["results"][0]["status"] == "duplicate"
    # a later file for the same account is matched without a person
    csv2 = b"date,account,value,currency\n2024-04-30,ApiAcc,600,CHF\n"
    r = client.post("/api/import", files=[("files", ("b.csv", csv2, "text/csv"))]).json()["results"]
    assert r[0]["status"] == "imported"
    accs = {a["name"]: a for a in client.get("/api/accounts").json()}
    assert accs["ApiAcc"]["last_snapshot"] == "2024-04-30"
    assert client.post("/api/import", files=[("files", ("x.bin", b"junk", "x"))]).json()["results"][0]["status"] == "failed"
