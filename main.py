import json
import os
import secrets
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Literal

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import Field
from starlette.concurrency import run_in_threadpool

import storage
from merge import Model, Source, Text, digest
from sample import sample


@asynccontextmanager
async def lifespan(app):
    app.state.pool = await run_in_threadpool(storage.start)
    try:
        yield
    finally:
        app.state.pool.close()


app = FastAPI(
    title="Sierra Vista · Member API",
    version="1.0.0",
    lifespan=lifespan,
    description="Synthetic data only. POST /v1/session for an isolated 15-minute sandbox. Paste its access_token in Authorize.",
)


@app.middleware("http")
async def audit(request: Request, call_next):
    start = time.perf_counter()
    try:
        if request.url.query:
            raise ValueError
        if request.method == "POST":
            if int(request.headers.get("content-length", "0")) > 1048576:
                return JSONResponse({"detail": "Maximum 1 MiB"}, 413)
            if (
                "transfer-encoding" in request.headers
                or "content-length" not in request.headers
            ):
                return JSONResponse({"detail": "Content-Length required"}, 411)
        response = await call_next(request)
    except ValueError:
        response = JSONResponse(
            {"detail": "Invalid input. Use JSON body fields only"}, 400
        )
    except Exception as exc:
        print(json.dumps({"error_type": type(exc).__name__}), flush=True)
        response = JSONResponse({"detail": "Service unavailable"}, 503)
    response.headers["Server-Timing"] = (
        f"app;dur={1000 * (time.perf_counter() - start):.2f}"
    )
    response.headers["Cache-Control"] = "no-store"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["X-Content-Type-Options"] = "nosniff"
    route = getattr(request.scope.get("route"), "name", "unknown")
    print(
        json.dumps(
            dict(
                route=route,
                status=response.status_code,
                ms=round(1000 * (time.perf_counter() - start), 2),
            )
        ),
        flush=True,
    )
    return response


@app.exception_handler(RequestValidationError)
async def validation(request, exc):
    return JSONResponse({"detail": "Invalid request fields"}, 422)


def scope(
    request: Request,
    auth: HTTPAuthorizationCredentials | None = Depends(HTTPBearer(auto_error=False)),
):
    if auth:
        with request.app.state.pool.connection() as db:
            session = db.execute(
                "SELECT tenant FROM sessions WHERE digest=%s AND expires>now()",
                (digest(auth.credentials),),
            ).fetchone()
            if session:
                return session["tenant"]
    raise HTTPException(401, "Session missing or expired")


@app.get("/", response_class=HTMLResponse, include_in_schema=False)
@app.get("/admin", response_class=HTMLResponse, include_in_schema=False)
@app.get("/today", response_class=HTMLResponse, include_in_schema=False)
def admin():
    return Path(__file__).with_name("admin.html").read_text(encoding="utf8")


@app.get("/health")
def health():
    return {"status": "ok"}


@app.get("/ready")
def ready(request: Request):
    with request.app.state.pool.connection() as db:
        db.execute("SELECT gid FROM golden LIMIT 0")
    return {"status": "ready"}


@app.post("/v1/session")
def session(request: Request, x_api_key: str | None = Header(None)):
    """Omit the key for a new private sandbox. The server key grants the persistent tenant."""
    key = os.getenv("API_KEY")
    if x_api_key is not None and (
        not key or not secrets.compare_digest(key.encode(), x_api_key.encode())
    ):
        raise HTTPException(401, "Invalid key")
    with request.app.state.pool.connection() as db:
        return storage.issue(db, x_api_key is not None)


@app.get("/v1/status")
def status(request: Request, tenant=Depends(scope)):
    with request.app.state.pool.connection() as db:
        return storage.status(db, tenant)


@app.post("/v1/ingest")
def ingest(
    request: Request,
    doc: dict,
    tenant=Depends(scope),
    x_source: Source = Header("atlasyn"),
):
    """Post one unmodified member page, claims envelope or v1 field dictionary."""
    with request.app.state.pool.connection() as db:
        return storage.ingest(db, tenant, x_source, doc)


@app.post("/v1/outcomes")
def outcomes(
    request: Request,
    doc: dict,
    tenant=Depends(scope),
    x_source: Source = Header("atlasyn"),
):
    """Record member_key, last_contact_at (offset required) and last_contact_outcome."""
    with request.app.state.pool.connection() as db:
        return storage.ingest(db, tenant, x_source, doc, outcome=True)


class Lookup(Model):
    source: Source = "atlasyn"
    member_key: Text


class Filters(Model):
    care_manager: Text | None = None
    open_gap: Literal["CBP", "GSD", "EED"] | None = None


class Search(Filters):
    outreach_only: bool = True
    review_only: bool = False
    limit: int = Field(20, ge=1, le=100)
    offset: int = Field(0, ge=0, le=5000000)


@app.post("/v1/member")
def member(request: Request, query: Lookup, tenant=Depends(scope)):
    with request.app.state.pool.connection() as db:
        return storage.lookup(db, tenant, query.source, query.member_key)


@app.post("/v1/search")
def search(request: Request, query: Search, tenant=Depends(scope)):
    """Prioritised by default. Set outreach_only false for all records or review."""
    with request.app.state.pool.connection() as db:
        if query.review_only:
            query = query.model_copy(update={"outreach_only": False})
        return storage.search(db, tenant, query)


@app.post("/v1/outreach")
def outreach(request: Request, query: Search, tenant=Depends(scope)):
    with request.app.state.pool.connection() as db:
        return storage.search(
            db, tenant, query.model_copy(update={"outreach_only": True})
        )


ScopedTenant = Annotated[str, Depends(scope)]


class TodaySettings(Model):
    today_enabled: bool | None = None
    boost_enabled: bool | None = None


@app.get("/v1/today/settings")
def today_settings(request: Request, tenant: ScopedTenant):
    with request.app.state.pool.connection() as db:
        return storage.today_settings(db, tenant)


@app.post("/v1/today/settings")
def configure_today(
    request: Request,
    settings: TodaySettings,
    tenant: ScopedTenant,
    x_api_key: str | None = Header(None),
):
    """Update one or both switches for this tenant. Persistent changes need the server key."""
    if not settings.model_dump(exclude_none=True):
        raise HTTPException(422, "Provide at least one switch")
    if tenant == "sierra" and (
        not x_api_key
        or not os.getenv("API_KEY")
        or not secrets.compare_digest(
            x_api_key.encode(), os.environ["API_KEY"].encode()
        )
    ):
        raise HTTPException(403, "Owner key required")
    with request.app.state.pool.connection() as db:
        return storage.configure_today(db, tenant, settings)


@app.post("/v1/today")
def today(request: Request, tenant: ScopedTenant, query: Filters | None = None):
    """Top 20 eligible calls by Pacific date, with +8 at 0–29 days to year-end."""
    with request.app.state.pool.connection() as db:
        return storage.today(db, tenant, query or Filters())


@app.post("/v1/today/example")
def today_example(request: Request, tenant: ScopedTenant):
    """Generate a full queue in an empty sandbox only."""
    if tenant == "sierra":
        raise HTTPException(403, "Sandbox only")
    with request.app.state.pool.connection() as db:
        db.execute("SELECT tenant FROM tenants WHERE tenant=%s FOR UPDATE", (tenant,))
        if db.execute(
            "SELECT 1 FROM receipts WHERE tenant=%s LIMIT 1", (tenant,)
        ).fetchone():
            raise HTTPException(409, "Use a fresh sandbox")
        doc = sample(25)[0]
        doc["snapshot_date"] = storage.pacific_day(db).isoformat()
        for i, row in enumerate(doc["data"]):
            row["risk_level"] = ("Low", "Moderate", "High", "Very High")[i % 4]
            row["open_gaps"] = ["CBP", "GSD", "EED"][: 1 + i % 3]
            row["first_name"] = "Example"
            row["last_name"] = f"Caller {i + 1:02d}"
            row["preferred_language"] = "en" if i % 4 else "es"
        return storage.ingest(db, tenant, "demo", doc)


@app.post("/v1/demo")
def demo(request: Request, tenant=Depends(scope)):
    """Load generated data only into an empty sandbox and verify replay inside the transaction."""
    if tenant == "sierra":
        raise HTTPException(403, "Sandbox only")
    with request.app.state.pool.connection() as db:
        db.execute("SELECT tenant FROM tenants WHERE tenant=%s FOR UPDATE", (tenant,))
        if db.execute(
            "SELECT 1 FROM receipts WHERE tenant=%s LIMIT 1", (tenant,)
        ).fetchone():
            raise HTTPException(409, "Use a fresh sandbox")
        docs = sample()
        inserted = sum(
            storage.ingest(db, tenant, "demo", doc)["inserted"] for doc in docs
        )
        before = storage.status(db, tenant)
        for doc in docs:
            receipt = storage.ingest(db, tenant, "demo", doc)
            if not receipt["replay"] or receipt["inserted"]:
                raise RuntimeError
        if before != storage.status(db, tenant):
            raise RuntimeError
        return {"inserted": inserted, "replay_verified": True}


@app.post("/v1/bookmarks")
def save_bookmark(request: Request, query: Lookup, tenant=Depends(scope)):
    """Return an opaque reference. Keep it in the request body, never in a URL."""
    with request.app.state.pool.connection() as db:
        storage.lookup(db, tenant, query.source, query.member_key)
        ref = digest([tenant, query.source, query.member_key])
        db.execute(
            """INSERT INTO bookmarks VALUES (%s,%s,%s,%s) ON CONFLICT DO NOTHING""",
            (tenant, ref, query.source, query.member_key),
        )
        return {"reference": ref}


class Bookmark(Model):
    reference: str = Field(pattern="^[a-f0-9]{64}$")


@app.post("/v1/bookmarks/resolve")
def resolve(request: Request, query: Bookmark, tenant=Depends(scope)):
    with request.app.state.pool.connection() as db:
        row = db.execute(
            "SELECT source,member_key FROM bookmarks WHERE tenant=%s AND reference=%s",
            (tenant, query.reference),
        ).fetchone()
        if not row:
            raise HTTPException(404, "Bookmark unavailable")
        return storage.lookup(db, tenant, row["source"], row["member_key"])


@app.get("/metrics", response_class=PlainTextResponse)
def metrics(request: Request, tenant=Depends(scope)):
    """Tenant-local gauges only. No per-member labels."""
    with request.app.state.pool.connection() as db:
        counts = storage.status(db, tenant)
    return "".join(
        f"# TYPE sierra_{k} gauge\nsierra_{k} {int(v)}\n"
        for k, v in counts.items()
        if k not in {"last_ingest", "latest_snapshot"}
    )


@app.get("/v1/rejections")
def rejections(request: Request, tenant=Depends(scope)):
    """File digests and rejected row positions. Repair the original locally before resending."""
    with request.app.state.pool.connection() as db:
        return db.execute(
            """SELECT digest AS receipt, report->>'kind' AS kind,
                    report->'rejected_rows' AS rows, report->'rejection_types' AS reasons
                    FROM receipts WHERE tenant=%s AND jsonb_array_length(report->'rejected_rows')>0
                    ORDER BY digest LIMIT 80""",
            (tenant,),
        ).fetchall()


@app.post("/v1/history")
def history(request: Request, query: Lookup, tenant=Depends(scope)):
    """Event provenance across current aliases without returning original payloads."""
    with request.app.state.pool.connection() as db:
        rows = db.execute(
            """SELECT e.kind,e.source,e.event_time FROM aliases a
           JOIN aliases linked ON a.tenant=linked.tenant AND a.gid=linked.gid
           JOIN events e ON (e.tenant,e.source,e.member_key)=(linked.tenant,linked.source,linked.member_key)
           WHERE a.tenant=%s AND a.source=%s AND a.member_key=%s
           ORDER BY e.event_time DESC,e.fingerprint LIMIT 100""",
            (tenant, query.source, query.member_key),
        ).fetchall()
        if not rows:
            raise HTTPException(404, "Member unavailable")
        return rows
