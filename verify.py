"""Exercise an isolated sandbox. Print aggregate results only."""

import argparse
import json
from math import ceil
from pathlib import Path
from secrets import token_hex
from time import perf_counter
from urllib.parse import urlparse

import httpx


def sample():
    rows = []
    for i in range(10):
        label = token_hex(8)
        rows.append(
            dict(
                member_key=label,
                first_name=label,
                last_name=label,
                birth_year=1970 + i,
                phone="0" * 10,
                sex="X",
                care_manager="test",
                preferred_language="es",
                open_gaps=["CBP", "EED"],
                risk_level="High" if i < 3 else "Low",
                contact_prefs=dict(phone=True, sms=False, do_not_contact=i == 1),
            )
        )
    return [
        dict(
            snapshot_date="2026-01-01", page=1, page_size=25, total_pages=1, data=rows
        ),
        dict(
            data=[
                dict(
                    member_key=rows[0]["member_key"],
                    code="CBP",
                    service_date="2026-01-02",
                    received_date="2026-01-03",
                )
            ]
        ),
    ]


def exercise(client, docs):
    session = client.post("/v1/session").raise_for_status().json()
    client.headers["Authorization"] = "Bearer " + session["access_token"]
    for doc in docs:
        result = client.post("/v1/ingest", json=doc).raise_for_status().json()
        assert not result["rejected_rows"] and not result["replay"]
    before = client.get("/v1/status").raise_for_status().json()
    for doc in docs:
        replay = client.post("/v1/ingest", json=doc).raise_for_status().json()
        assert replay["replay"] and replay["inserted"] == 0
    assert client.get("/v1/status").json() == before
    records = []
    offset = 0
    while offset is not None:
        data = (
            client.post(
                "/v1/search",
                json={"outreach_only": False, "limit": 100, "offset": offset},
            )
            .raise_for_status()
            .json()
        )
        records.extend(data["members"])
        offset = data["next_offset"]
    assert len(records) == before["members"]
    assert all(
        not r["outreach_eligible"]
        for r in records
        if r["contact_prefs"].get("do_not_contact") or r["deceased_date"]
    )
    before.pop("last_ingest")
    return before, records


def verify(url, folder, n):
    if folder:
        if urlparse(url).hostname not in {"localhost", "127.0.0.1"}:
            raise SystemExit("Use a local server for private export verification")
        names = [f"members_page_{i}" for i in range(1, 6)] + [
            "recent_claims",
            "metadata",
        ]
        docs = [
            json.loads((folder / (name + ".json")).read_text(encoding="utf-8-sig"))
            for name in names
        ]
    else:
        docs = sample()
    with httpx.Client(base_url=url, timeout=90) as client:
        assert client.get("/ready").raise_for_status().json()["status"] == "ready"
        assert client.get("/v1/status").status_code == 401
        first = exercise(client, docs)
        second = exercise(client, docs[::-1])
        assert first == second
        counts, records = second
        assert counts["members"] == (112 if folder else 10)
        assert counts["closed"] == (4 if folder else 1)
        print("Replays and reverse order passed", counts)
        durations = []
        for i in range(n):
            r = records[i % len(records)]
            start = perf_counter()
            response = client.post("/v1/member", json={"member_key": r["member_key"]})
            durations.append((perf_counter() - start) * 1000)
            assert response.raise_for_status().json() == r
        print(
            "Warm sequential lookup p95 (ms)",
            round(sorted(durations)[ceil(0.95 * n) - 1], 2),
            "samples",
            n,
        )


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--url", default="http://127.0.0.1:8000")
    parser.add_argument("--folder", type=Path)
    parser.add_argument("--samples", type=int, default=100)
    args = parser.parse_args()
    verify(args.url, args.folder, args.samples)
