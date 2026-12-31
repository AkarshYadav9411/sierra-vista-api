"""All data operations receive a tenant resolved from an expiring session."""

import os
import secrets
from pathlib import Path

from fastapi import HTTPException
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool
from pydantic import ValidationError

from merge import RISK, day, digest, normalize, reduce_events


def start():
    pool = ConnectionPool(
        os.environ["DATABASE_URL"],
        min_size=1,
        max_size=6,
        kwargs={"row_factory": dict_row},
        timeout=8,
        open=True,
    )
    with pool.connection() as db:
        db.execute(Path(__file__).with_name("schema.sql").read_text())
    return pool


def issue(db, owner):
    token = secrets.token_urlsafe(32)
    tenant = "sierra" if owner else secrets.token_hex(16)
    db.execute("DELETE FROM sessions WHERE expires<=now()")
    db.execute("DELETE FROM tenants WHERE expires<=now()")
    if not owner:
        db.execute("SELECT pg_advisory_xact_lock(768311)")
        if (
            db.execute(
                "SELECT count(*) AS n FROM tenants WHERE expires IS NOT NULL"
            ).fetchone()["n"]
            >= 100
        ):
            raise HTTPException(429, "Sandbox capacity reached")
    db.execute(
        """INSERT INTO tenants(tenant,expires)
               VALUES (%s,CASE WHEN %s THEN NULL ELSE now()+interval '15 minutes' END)
               ON CONFLICT DO NOTHING""",
        (tenant, owner),
    )
    db.execute(
        "INSERT INTO sessions VALUES (%s,%s,now()+interval '15 minutes')",
        (digest(token), tenant),
    )
    return {"access_token": token, "token_type": "bearer", "expires_in": 900}


def refresh(db, tenant):
    events = db.execute(
        """SELECT * FROM events WHERE tenant=%s
                      ORDER BY event_time,fingerprint,source,member_key""",
        (tenant,),
    ).fetchall()
    db.execute("DELETE FROM golden WHERE tenant=%s", (tenant,))
    records, links = [], []

    for aliases, r in reduce_events(events):
        gid = digest(aliases[0])
        records.append(
            (
                tenant,
                gid,
                Jsonb(r),
                r.get("care_manager"),
                r["open_gaps"],
                r["outreach_eligible"],
                RISK.get(r.get("risk_level"), 0),
                r["last_contact_at"],
                r["needs_review"],
            )
        )
        links.extend((tenant, src, key, gid) for src, key in aliases)
    with db.cursor() as cur:
        cur.executemany(
            "INSERT INTO golden VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)", records
        )
        cur.executemany("INSERT INTO aliases VALUES (%s,%s,%s,%s)", links)


def unpack(doc):
    if not isinstance(doc, dict):
        raise HTTPException(422, "Expected a vendor export object")
    if "api_version" in doc and "data" not in doc:
        fields = doc.get("fields")
        if (
            doc["api_version"] != "v1"
            or not isinstance(fields, dict)
            or not {
                "member_key",
                "risk_level",
                "open_gaps",
                "last_contact_at",
                "contact_prefs",
                "deceased_date",
            }.issubset(fields)
        ):
            raise HTTPException(422, "Unsupported field dictionary")
        return "metadata", [], None
    data = doc.get("data")
    if not isinstance(data, list) or len(data) > 1000:
        raise HTTPException(422, "Expected a data array of at most 1000 rows")
    if "snapshot_date" in doc:
        try:
            stamp = day(doc["snapshot_date"])
        except ValueError:
            raise HTTPException(422, "Invalid snapshot_date")
        if any(
            type(doc.get(k)) is not int or doc[k] < 1
            for k in ("page", "page_size", "total_pages")
        ) or (doc["page"] > doc["total_pages"] or len(data) > doc["page_size"]):
            raise HTTPException(422, "Invalid pagination")
        return "member", data, stamp
    if set(doc) != {"data"}:
        raise HTTPException(422, "Unsupported envelope")
    return "claim", data, None


def ingest(db, tenant, source, doc, outcome=False):
    kind, rows, snapshot = ("outcome", [doc], None) if outcome else unpack(doc)
    batch = digest([source, kind, doc])
    db.execute("SELECT tenant FROM tenants WHERE tenant=%s FOR UPDATE", (tenant,))
    prior = db.execute(
        "SELECT report FROM receipts WHERE tenant=%s AND digest=%s", (tenant, batch)
    ).fetchone()
    if prior:
        return dict(
            prior["report"],
            replay=True,
            inserted=0,
            duplicates=prior["report"]["accepted"],
        )
    if tenant != "sierra":
        if (
            db.execute(
                "SELECT count(*) n FROM receipts WHERE tenant=%s", (tenant,)
            ).fetchone()["n"]
            >= 80
        ):
            raise HTTPException(429, "Sandbox file quota reached")
        if (
            db.execute(
                "SELECT count(*) n FROM events WHERE tenant=%s", (tenant,)
            ).fetchone()["n"]
            + len(rows)
            > 2000
        ):
            raise HTTPException(429, "Sandbox row quota reached")
    errors, valid, reasons = [], [], []
    for i, raw in enumerate(rows, 1):
        try:
            timestamp, row = normalize(kind, raw, snapshot)
        except (ValueError, OverflowError) as exc:
            errors.append(i)
            reasons.append(
                "schema"
                if isinstance(exc, ValidationError)
                else "invalid_time_or_empty_row"
            )
            continue
        valid.append(
            (
                tenant,
                source,
                kind,
                row["member_key"],
                timestamp,
                digest(row),
                Jsonb(row),
            )
        )
    if outcome:
        if not valid:
            raise HTTPException(422, "Invalid outcome")
        member = lookup(db, tenant, source, valid[0][3])
        if not member["outreach_eligible"]:
            raise HTTPException(409, "Outreach excluded")
    with db.cursor() as cur:
        cur.executemany(
            """INSERT INTO events VALUES (%s,%s,%s,%s,%s,%s,%s)
                         ON CONFLICT DO NOTHING""",
            valid,
        )
        inserted = cur.rowcount if valid else 0
    if inserted:
        refresh(db, tenant)
        db.execute(
            "UPDATE tenants SET last_ingest=clock_timestamp() WHERE tenant=%s",
            (tenant,),
        )
    report = dict(
        kind=kind,
        total=len(rows),
        accepted=len(valid),
        inserted=inserted,
        duplicates=len(valid) - inserted,
        rejected_rows=errors,
        rejection_types=reasons,
        receipt=batch,
        replay=False,
    )
    db.execute("INSERT INTO receipts VALUES (%s,%s,%s)", (tenant, batch, Jsonb(report)))
    return report


def lookup(db, tenant, source, key):
    row = db.execute(
        """SELECT record FROM aliases JOIN golden USING (tenant,gid)
                    WHERE tenant=%s AND source=%s AND member_key=%s""",
        (tenant, source, key),
    ).fetchone()
    if not row:
        raise HTTPException(404, "Member unavailable")
    return row["record"]


def search(db, tenant, q):
    conditions = ["tenant=%s"]
    args = [tenant]
    if q.care_manager:
        conditions.append("manager=%s")
        args.append(q.care_manager)
    if q.open_gap:
        conditions.append("%s=ANY(gaps)")
        args.append(q.open_gap)
    if q.outreach_only:
        conditions.append("eligible")
    if q.review_only:
        conditions.append("review")
    rows = db.execute(
        "SELECT record FROM golden WHERE "
        + " AND ".join(conditions)
        + """
           ORDER BY risk DESC,cardinality(gaps) DESC,last_contact ASC NULLS FIRST,gid
           LIMIT %s OFFSET %s""",
        args + [q.limit + 1, q.offset],
    ).fetchall()
    return dict(
        members=[x["record"] for x in rows[: q.limit]],
        next_offset=q.offset + q.limit if len(rows) > q.limit else None,
    )


def today_settings(db, tenant):
    return db.execute(
        "SELECT today_enabled, boost_enabled FROM today_settings WHERE tenant=%s",
        (tenant,),
    ).fetchone() or {"today_enabled": True, "boost_enabled": True}


def configure_today(db, tenant, settings):
    # Partial changes must not undo concurrent changes to the other switch.
    return db.execute(
        """INSERT INTO today_settings AS s (tenant,today_enabled,boost_enabled)
           VALUES (%s,coalesce(%s,true),coalesce(%s,true))
           ON CONFLICT (tenant) DO UPDATE SET
             today_enabled=coalesce(%s,s.today_enabled),
             boost_enabled=coalesce(%s,s.boost_enabled)
           RETURNING today_enabled,boost_enabled""",
        (
            tenant,
            settings.today_enabled,
            settings.boost_enabled,
            settings.today_enabled,
            settings.boost_enabled,
        ),
    ).fetchone()


def pacific_day(db):
    return db.execute(
        "SELECT (CURRENT_TIMESTAMP AT TIME ZONE 'America/Los_Angeles')::date AS day"
    ).fetchone()["day"]


def today(db, tenant, query):
    settings = today_settings(db, tenant)
    if not settings["today_enabled"]:
        raise HTTPException(404, "Today's 20 is disabled")
    day = pacific_day(db)
    # One row per eligible golden record. Rank the full pool BEFORE the cap.
    # Four points per risk step dominates all three possible gap counts.
    rows = db.execute(
        """WITH candidates AS (
             SELECT record, gid, last_contact,
                    4 * risk + cardinality(gaps) AS base_score,
                    make_date(left(record->>'snapshot_date',4)::int,12,31) AS deadline
             FROM golden
             WHERE tenant=%(tenant)s AND eligible
               AND (%(manager)s::text IS NULL OR manager=%(manager)s)
               AND (%(gap)s::text IS NULL OR %(gap)s=ANY(gaps))
           ), weighted AS (
             SELECT *, CASE WHEN %(boost)s AND deadline - %(day)s BETWEEN 0 AND 29
                            THEN 8 ELSE 0 END AS deadline_boost
             FROM candidates
           )
           SELECT record AS member, base_score, deadline, deadline_boost,
                  base_score + deadline_boost AS priority
           FROM weighted
           ORDER BY priority DESC, base_score DESC, last_contact ASC NULLS FIRST, gid
           LIMIT 20""",
        {
            "tenant": tenant,
            "manager": query.care_manager,
            "gap": query.open_gap,
            "boost": settings["boost_enabled"],
            "day": day,
        },
    ).fetchall()
    return dict(as_of=day, members=rows, **settings)


def status(db, tenant):
    return db.execute(
        """SELECT last_ingest,
        (SELECT count(*) FROM aliases WHERE tenant=t.tenant) AS source_keys,
        (SELECT count(*) FROM events WHERE tenant=t.tenant AND kind='claim') AS claims,
        (SELECT count(*) FROM events e WHERE e.tenant=t.tenant AND kind='claim'
          AND NOT EXISTS(SELECT 1 FROM aliases a WHERE (a.tenant,a.source,a.member_key)=
                          (e.tenant,e.source,e.member_key))) AS unmatched_claims,
        (SELECT coalesce(sum(jsonb_array_length(report->'rejected_rows')),0)
           FROM receipts WHERE tenant=t.tenant) AS rejected,
        g.* FROM tenants t CROSS JOIN LATERAL (
            SELECT count(*) AS members,count(*) FILTER(WHERE eligible) AS eligible,
              count(*) FILTER(WHERE review) AS review,
              coalesce(sum(jsonb_array_length(record->'closed_by_claim')),0) AS closed,
              max(record->>'snapshot_date') AS latest_snapshot
              FROM golden WHERE tenant=t.tenant
        ) g WHERE t.tenant=%s""",
        (tenant,),
    ).fetchone()
