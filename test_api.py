"""Integration tests use separate short-lived tenants and generated records."""

import secrets
from concurrent.futures import ThreadPoolExecutor
from datetime import date

import pytest
from fastapi.testclient import TestClient

from main import app
from merge import digest


@pytest.fixture(scope="module")
def api():
    with TestClient(app) as client:
        yield client


def login(api):
    token = api.post("/v1/session").json()["access_token"]
    return {"Authorization": "Bearer " + token}


@pytest.fixture
def auth(api):
    return login(api)


def member(**kwargs):
    generated = secrets.token_hex(8)
    return dict(
        dict(
            member_key=generated,
            first_name=generated,
            last_name=generated,
            sex="X",
            birth_year=1980,
            phone="0" * 10,
            risk_level="High",
            preferred_language="es",
            care_manager="team",
            open_gaps=["CBP", "GSD"],
            contact_prefs=dict(phone=True, sms=False, do_not_contact=False),
        ),
        **kwargs,
    )


def page(*rows, day="01"):
    return dict(
        data=list(rows),
        snapshot_date="2026-01-" + day,
        page=1,
        page_size=25,
        total_pages=1,
    )


def send(api, h, doc, src="atlasyn"):
    r = api.post("/v1/ingest", headers={**h, "X-Source": src}, json=doc)
    assert r.status_code == 200
    return r.json()


def read(api, h, m, src="atlasyn"):
    return api.post(
        "/v1/member", headers=h, json=dict(source=src, member_key=m["member_key"])
    )


def status(api, h):
    return api.get("/v1/status", headers=h).json()


def search(api, h, **filters):
    return api.post("/v1/search", json=filters, headers=h).json()["members"]


def test_live(api):
    assert api.get("/health").json()["status"] == "ok"
    assert api.get("/ready").status_code == 200
    assert "Ingestion status" in api.get("/admin").text
    assert api.get("/v1/status").status_code == 401
    assert api.get("/v1/status?x=1").status_code == 400


def test_tenant_isolation_and_expiry(api, auth):
    other = login(api)
    m = member()
    send(api, auth, page(m))
    assert read(api, other, m).status_code == 404
    assert not search(api, other)
    send(api, other, page(dict(m, risk_level="Low")))
    assert read(api, auth, m).json()["risk_level"] == "High"
    with api.app.state.pool.connection() as db:
        db.execute(
            "UPDATE sessions SET expires=now() WHERE digest=%s",
            (digest(auth["Authorization"].split()[1]),),
        )
    assert read(api, auth, m).status_code == 401


def test_concurrency(api, auth):
    row = member()
    with ThreadPoolExecutor(6) as pool:
        results = list(pool.map(lambda _: send(api, auth, page(row)), range(8)))
    assert sum(r["inserted"] for r in results) == 1
    before = status(api, auth)
    assert send(api, auth, page(row, row))["duplicates"] == 2
    assert status(api, auth) == before


def test_time_and_nulls(api, auth):
    m = member(
        last_contact_at="2026-01-01T02:00:00+02:00", last_contact_outcome="connected"
    )
    later = dict(
        m,
        care_manager=None,
        risk_level="Very High",
        last_contact_at=None,
        last_contact_outcome=None,
    )
    send(api, auth, page(later, day="02"))
    send(api, auth, page(m))
    assert (
        send(api, auth, page(dict(m, last_contact_at="2026-01-01T00:00:00Z")))[
            "inserted"
        ]
        == 0
    )
    r = read(api, auth, m).json()
    assert r["care_manager"] == "team" and r["risk_level"] == "Very High"
    assert r["last_contact_at"].endswith("+00:00")


@pytest.mark.parametrize("field", ["contact_prefs", "deceased_date"])
def test_restriction_survives_newer_snapshot(api, auth, field):
    m = member()
    blocked = dict(m, member_key=secrets.token_hex(10))
    blocked[field] = (
        {"do_not_contact": True} if field == "contact_prefs" else "2025-12-31"
    )
    send(api, auth, page(m, day="03"))
    send(api, auth, page(blocked), "second")
    assert read(api, auth, blocked, "second").json() == read(api, auth, m).json()
    assert status(api, auth)["members"] == 1
    assert not search(api, auth)
    assert len(search(api, auth, outreach_only=False)) == 1


def test_uncertain_identity(api, auth):
    a = member()
    b = dict(a, member_key=secrets.token_hex(10), first_name=secrets.token_hex(10))
    send(api, auth, page(a, b, member()))
    assert len(search(api, auth, review_only=True, outreach_only=False)) == 2
    assert len(search(api, auth)) == 1


def test_claim_order_and_codes(api, auth):
    m = member()
    c = dict(
        member_key=m["member_key"],
        service_date="2026-01-02",
        received_date="2026-01-04",
        code="GSD",
    )
    claims = dict(
        data=[
            c,
            c,
            dict(c, code="A1C-LAB"),
            dict(c, code="CBP", service_date="2025-12-25"),
        ]
    )
    assert send(api, auth, claims)["duplicates"] == 1
    assert status(api, auth)["unmatched_claims"] == 3
    send(api, auth, page(m))
    assert read(api, auth, m).json()["open_gaps"] == ["CBP"]
    assert send(api, auth, claims)["replay"]
    send(api, auth, page(m, day="05"))
    assert len(read(api, auth, m).json()["open_gaps"]) == 2


def test_priority_and_filters(api, auth):
    rows = [
        member(risk_level="Low"),
        member(care_manager="other"),
        member(open_gaps=["EED"]),
        member(last_contact_at="2025-12-01T12:00:00Z"),
        member(),
        member(open_gaps=[]),
    ]
    send(api, auth, page(*rows))
    assert [
        x["member_key"] for x in search(api, auth, care_manager="team", open_gap="CBP")
    ] == [rows[i]["member_key"] for i in (4, 3, 0)]
    assert len(search(api, auth, limit=2, offset=4)) == 1
    assert len(search(api, auth, open_gap="EED")) == 1


def test_invalid_and_logs(api, auth, capsys):
    m = member()
    doc = page(m, dict(m, birth_year=-1), None)
    result = send(api, auth, doc)
    assert result["rejected_rows"] == [2, 3]
    assert send(api, auth, doc)["replay"]
    assert status(api, auth)["rejected"] == 2
    bad = api.post("/v1/member", headers=auth, json=m)
    assert bad.status_code == 422
    assert m["member_key"] not in bad.text + capsys.readouterr().out
    assert api.post("/v1/ingest", headers=auth, json={}).status_code == 422


def test_same_timestamp_conflict(api, auth):
    m = member()
    send(api, auth, page(m, dict(m, care_manager="other")))
    assert read(api, auth, m).json()["needs_review"]
    assert not search(api, auth)


def test_outcome_replay(api, auth):
    m = member()
    send(api, auth, page(m))
    data = dict(
        member_key=m["member_key"],
        last_contact_at="2026-01-02T12:00:00Z",
        last_contact_outcome="connected",
    )
    for i in range(2):
        assert (
            api.post("/v1/outcomes", headers=auth, json=data).json()["inserted"]
            == 1 - i
        )
    assert read(api, auth, m).json()["last_contact_outcome"] == "connected"


def test_bookmarks(api, auth):
    row = member()
    send(api, auth, page(row))
    ref = api.post(
        "/v1/bookmarks", headers=auth, json={"member_key": row["member_key"]}
    ).json()
    assert "reference" in ref
    endpoint = "/v1/bookmarks/resolve"
    assert api.post(endpoint, headers=login(api), json=ref).status_code == 404
    assert (
        api.post(endpoint, headers=auth, json=ref).json() == read(api, auth, row).json()
    )


def test_demo(api, auth):
    assert api.post("/v1/demo", headers=auth, json={}).json()["replay_verified"]
    assert status(api, auth)["eligible"] == 9
    assert api.post("/v1/demo", headers=auth, json={}).status_code == 409
    assert (
        api.post("/v1/ingest", headers=auth, content=b"x" * 1048577).status_code == 413
    )


def test_observability_is_scoped(api, auth):
    other = login(api)
    a = member()
    result = send(api, auth, page(a, None))
    report = api.get("/v1/rejections", headers=auth).json()
    assert report[0]["receipt"] == result["receipt"] and report[0]["rows"] == [2]
    assert api.get("/v1/rejections", headers=other).json() == []
    q = {"member_key": a["member_key"]}
    assert api.post("/v1/history", json=q, headers=other).status_code == 404
    assert len(api.post("/v1/history", json=q, headers=auth).json()) == 1
    assert "sierra_members 1" in api.get("/metrics", headers=auth).text
    assert api.get("/metrics").status_code == 401


def test_blocked_outcome_and_shared_phone(api, auth):
    blocked = member(contact_prefs={"phone": True, "do_not_contact": True})
    send(api, auth, page(blocked, member()))
    assert status(api, auth)["members"] == 2
    data = dict(
        member_key=blocked["member_key"],
        last_contact_at="2026-04-12T10:00:00Z",
        last_contact_outcome="test",
    )
    assert api.post("/v1/outcomes", json=data, headers=auth).status_code == 409
    assert len(search(api, auth)) == 1


def test_transaction_failure_rolls_back(api, auth, monkeypatch):
    import storage

    doc = page(member())

    def fail(*args):
        raise RuntimeError("transaction test")

    with monkeypatch.context() as patch:
        patch.setattr(storage, "refresh", fail)
        assert api.post("/v1/ingest", headers=auth, json=doc).status_code == 503
    assert status(api, auth)["last_ingest"] is None
    assert send(api, auth, doc)["inserted"] == 1


def test_conflicting_channel_permissions(api, auth):
    m = member()
    send(api, auth, page(m))
    send(api, auth, page(dict(m, contact_prefs={"phone": False}), day="03"))
    send(api, auth, page(m, day="04"))
    assert not read(api, auth, m).json()["contact_prefs"]["phone"]
    assert not search(api, auth)


TODAY = "/v1/today"
SETTINGS = TODAY + "/settings"


def calls(api, auth, **filters):
    result = api.post(TODAY, headers=auth, json=filters)
    assert result.status_code == 200
    return result.json()["members"]


@pytest.mark.parametrize(
    "day, expected",
    [
        ("2026-11-30", 0),
        ("2026-12-01", 0),
        ("2026-12-02", 8),
        ("2026-12-31", 8),
        ("2027-01-01", 0),
    ],
)
def test_deadline_boundary(api, auth, monkeypatch, day, expected):
    monkeypatch.setattr("storage.pacific_day", lambda db: date.fromisoformat(day))
    send(api, auth, page(member(open_gaps=["EED", "CBP", "GSD"])))
    (row,) = calls(api, auth)
    assert row["deadline"] == "2026-12-31"
    assert row["base_score"] == 15
    assert row["deadline_boost"] == expected
    assert row["priority"] == 15 + expected


def test_boost_before_limit_and_no_change_to_existing_lists(api, auth, monkeypatch):
    monkeypatch.setattr("storage.pacific_day", lambda db: date(2026, 12, 2))
    older = [member(risk_level="High") for _ in range(21)]
    send(api, auth, dict(page(*older), snapshot_date="2025-12-10"))
    current = member(risk_level="Moderate", care_manager="second", open_gaps=["EED"])
    send(api, auth, page(current))
    original = search(api, auth)
    assert len(original) == 20 and current["member_key"] not in [
        m["member_key"] for m in original
    ]
    boosted = calls(api, auth)
    assert len(boosted) == 20
    assert boosted[0]["member"]["member_key"] == current["member_key"]
    assert boosted[0]["priority"] == 17
    assert calls(api, auth, care_manager="second", open_gap="EED") == boosted[:1]
    assert not calls(api, auth, care_manager="team", open_gap="EED")
    assert api.post(SETTINGS, headers=auth, json={"boost_enabled": False}).is_success
    plain = calls(api, auth)
    assert [r["member"] for r in plain] == original
    assert all(r["deadline_boost"] == 0 for r in plain)
    assert search(api, auth) == original
    assert api.post("/v1/outreach", headers=auth, json={}).json()["members"] == original


def test_today_flags_are_independent_and_tenant_scoped(api, auth):
    other = login(api)
    send(api, auth, page(member()))
    assert not calls(api, other)
    assert api.get(SETTINGS).status_code == api.post(TODAY, json={}).status_code == 401
    assert (
        api.post(SETTINGS, headers=auth, json={"today_enabled": "false"}).status_code
        == 422
    )
    for flag in ("boost_enabled", "today_enabled"):
        assert api.post(SETTINGS, headers=auth, json={flag: False}).status_code == 200
    assert api.post(TODAY, headers=auth, json={}).status_code == 404
    assert len(search(api, auth)) == 1
    assert api.get(SETTINGS, headers=other).json() == {
        "today_enabled": True,
        "boost_enabled": True,
    }
    assert (
        api.post(SETTINGS, headers=auth, json={"today_enabled": True}).json()[
            "boost_enabled"
        ]
        is False
    )
    assert len(calls(api, auth)) == 1


def test_today_consent_review_and_ties(api, auth):
    allowed = [member(), member(last_contact_at="2026-01-01T00:00:00Z"), member()]
    send(
        api,
        auth,
        page(
            *allowed,
            member(deceased_date="2026-01-01"),
            member(contact_prefs={"do_not_contact": True, "phone": True}),
            member(open_gaps=[]),
            member(first_name=None),
        ),
    )
    rows = calls(api, auth)
    assert len(rows) == 3
    assert [r["member"] for r in rows] == search(api, auth)
    assert rows[-1]["member"]["last_contact_at"] is not None
    assert (
        api.post(TODAY, headers=auth, json={"outreach_only": False}).status_code == 422
    )


def test_today_example(api, auth):
    assert api.get("/today").status_code == 200
    assert api.post(TODAY + "/example", headers=auth, json={}).json()["inserted"] == 25
    assert status(api, auth)["eligible"] == 24
    assert len(calls(api, auth)) == 20
    assert api.post(TODAY + "/example", headers=auth, json={}).status_code == 409


def test_persistent_flags_require_owner_key(api, monkeypatch):
    key = secrets.token_urlsafe(24)
    monkeypatch.setenv("API_KEY", key)
    session = api.post("/v1/session", headers={"X-API-Key": key}).json()
    headers = {"Authorization": "Bearer " + session["access_token"]}
    assert (
        api.post(SETTINGS, headers=headers, json={"today_enabled": False}).status_code
        == 403
    )
    assert api.post(TODAY + "/example", headers=headers, json={}).status_code == 403


def test_today_replay_and_reverse_order(api, auth):
    a, b = member(), member()
    first, second = page(a, b), page(dict(a, risk_level="Low"), day="15")
    reverse = login(api)
    for h, docs in [(auth, [first, second]), (reverse, [second, first])]:
        for doc in docs:
            send(api, h, doc)
            assert send(api, h, doc)["replay"]
    assert calls(api, auth) == calls(api, reverse)
