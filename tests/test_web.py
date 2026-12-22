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


@pytest.mark.parametrize("path", ["/", "/savings", "/history", "/accounts", "/import", "/settings", "/healthz"])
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
    for path in ("/", "/savings", "/history", "/accounts", "/import", "/settings"):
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


def _chart_json(html: str, chart_id: str = "c-acct") -> dict:
    import json
    import re

    m = re.search(rf'<script type="application/json" id="{chart_id}-data">(.*?)</script>', html, re.S)
    assert m, "chart data block missing"
    return json.loads(m.group(1).replace("\\u0027", "'"))


@pytest.mark.parametrize("key", ["sole_a", "sole_b", "joint"])
def test_account_page_ok(client, seeded, key):
    acc = seeded[key]
    for params in ({}, {"p": seeded["a"].id}, {"p": seeded["b"].id}):
        r = client.get(f"/accounts/{acc.id}", params=params)
        assert r.status_code == 200 and acc.name in r.text
        assert "http://" not in r.text and "https://" not in r.text
    client.get("/", params={"p": ""})  # reset the person cookie


def test_account_page_404(client):
    assert client.get("/accounts/9999").status_code == 404


def test_account_links(client, seeded):
    href = f'href="/accounts/{seeded["sole_a"].id}"'
    for path in ("/accounts", "/history", "/"):
        assert href in client.get(path).text


def test_account_page_flags_estimated_months(client, seeded):
    html = client.get(f"/accounts/{seeded['sole_a'].id}").text
    d = _chart_json(html)
    assert len(d["labels"]) == len(d["values"]) == len(d["estimated"])
    by = dict(zip(d["labels"], d["estimated"], strict=True))
    assert by["2024-01"] is False and by["2024-06"] is False
    assert by["2024-03"] is True and by["2024-08"] is True
    assert "estimated" in html


def test_account_page_person_scope_uses_share(client, seeded):
    joint = seeded["joint"]
    full = _chart_json(client.get(f"/accounts/{joint.id}").text)
    half = _chart_json(client.get(f"/accounts/{joint.id}", params={"p": seeded["a"].id}).text)
    assert half["values"] == pytest.approx([v / 2 for v in full["values"]], abs=0.01)
    client.get("/", params={"p": ""})


def test_account_page_daily_toggle(client, seeded, session):
    from datetime import timedelta
    from decimal import Decimal

    from app.services.monthly import rebuild_monthly

    acc = seeded["sole_a"]
    day = date(2019, 1, 1)
    session.add_all(Snapshot(account_id=acc.id, date=day + timedelta(days=i), value_native=Decimal(1000 + i),
                             value_chf=Decimal(1000 + i), source="ibkr_api") for i in range(1700))
    session.commit()
    rebuild_monthly(session, [acc.id], today=date(2024, 8, 15))
    html = client.get(f"/accounts/{acc.id}").text
    assert "Daily" in html and _chart_json(html)["daily"] is False
    d = _chart_json(client.get(f"/accounts/{acc.id}", params={"daily": 1}).text)
    assert d["daily"] is True and 1000 < len(d["labels"]) <= 1500
    assert d["labels"][0] == "2019-01-01"
    one_year = _chart_json(client.get(f"/accounts/{acc.id}", params={"daily": 1, "range": "1y"}).text)
    assert len(one_year["labels"]) < len(d["labels"])
    # the raw snapshot list is paginated; "show all" lists everything
    assert client.get(f"/accounts/{acc.id}").text.count("/snapshots/") == 50
    assert client.get(f"/accounts/{acc.id}", params={"snaps": "all"}).text.count("/snapshots/") > 1700


def test_account_page_snapshot_actions_return_to_account(client, seeded, session):
    acc = seeded["sole_a"]
    r = client.post(f"/accounts/{acc.id}/snapshot", data={"date": "2024-07-31", "value": "10", "currency": "CHF",
                                                          "next": f"/accounts/{acc.id}"}, follow_redirects=False)
    assert r.headers["location"].startswith(f"/accounts/{acc.id}?")
    snap = session.query(Snapshot).filter_by(account_id=acc.id, date=date(2024, 7, 31)).one()
    r = client.post(f"/snapshots/{snap.id}/delete", data={"next": "//evil.example"}, follow_redirects=False)
    assert r.headers["location"].startswith("/accounts?")


def test_api_summary_matches_totals(client, seeded, session):
    from app.services.networth import changes, current_totals

    def check(d, scope):
        t = current_totals(session, scope)
        assert d["net_worth"] == round(float(t.total), 2)
        assert d["assets"] == round(float(t.assets), 2) and d["liabilities"] == round(float(t.liabilities), 2)
        assert d["liquid"] == round(float(t.liquid), 2) and d["locked"] == round(float(t.locked), 2)
        assert d["by_pillar"] == {k: round(float(v), 2) for k, v in t.by_pillar.items()}
        assert d["by_provider"] == {k: round(float(v), 2) for k, v in t.by_provider.items()}
        ch = changes(session, scope)
        assert d["change_1m"] == (round(float(ch["1m"]["chf"]), 2) if ch["1m"] else None)
        assert d["currency"] == "CHF" and d["as_of"] == date.today().isoformat()
        assert [a["value"] for a in d["accounts"]] == [round(float(r.value), 2) for r in t.rows]

    hh = client.get("/api/summary").json()
    check(hh, None)
    assert [p["name"] for p in hh["persons"]] == ["Alice", "Bob"]
    a = client.get("/api/summary", params={"person_id": seeded["a"].id}).json()
    check(a, seeded["a"].id)
    assert a["net_worth"] == 1500 + 2200.0 and [p["name"] for p in a["persons"]] == ["Alice"]
    # the joint account is split by share: Alice has her own 1500 plus half of 4400
    assert {x["name"]: x["value"] for x in a["accounts"]} == {"A cash": 1500.0, "Joint": 2200.0}
    assert client.get("/api/summary", params={"person_id": 999}).status_code == 404
