# Sierra Vista | Golden record service

[Today's 20](https://sierra-vista-api.onrender.com/today) · [Live admin](https://sierra-vista-api.onrender.com/) · [OpenAPI](https://sierra-vista-api.onrender.com/docs) · [Health](https://sierra-vista-api.onrender.com/health) · [Readiness](https://sierra-vista-api.onrender.com/ready)

FastAPI accepts incremental JSON exports and builds a tenant-specific member record from multiple source keys. PostgreSQL stores the event history, current records, aliases and import receipts. This evaluation deployment is for synthetic input only.

## Stage 3 · Today's 20

Open [Today's 20](https://sierra-vista-api.onrender.com/today) and click **Try 25 sample records**. This creates a fresh sandbox with 24 eligible members and one opt-out. The queue shows the first 20 eligible calls. Toggle **Deadline boost (+8)** to compare scores. Switch **Today's 20** off to hide the queue, then on to restore it. Both switches apply immediately to that sandbox. The **Admin** and **Today's 20** navigation links share the active session.

**Ranking.** The original list orders by risk and number of open gaps. Four points per risk level plus one per open gap preserves that order because there are only three measures. Risk levels range from 1 (Low) to 4 (Very High), with missing risk scored 0. After eligibility and optional manager and gap filters, the database awards eight points once per member, sorts by total score, then base score, oldest contact (missing first) and stable internal key, and takes at most 20. Scores are computed on read. No calls are placed and no records are reserved.

**Deadline assumption.** The files have no measure-year field. Use December 31 of the golden record's snapshot year and today's date in America/Los_Angeles. December 1 is exactly 30 days away and earns zero. December 2 through 31 earns +8. An expired year earns zero. When every member has the same deadline, scores can change without changing order. Mixed years can change who makes the cut. A stale snapshot or a different reporting calendar could misrank a member. Confirm the calendar before production.

**Rollback.** The new routes in `main.py` use a separate ranking query in `storage.py`. Both flags default on. POST `{"boost_enabled":false}` to `/v1/today/settings` for the original order or `{"today_enabled":false}` to disable the queue (404). Send true to restore either. Supply the tenant bearer token and, for the persistent tenant only, the owner key in X-API-Key. GET the same route to inspect the current settings. Changes persist in the tenant's PostgreSQL settings row. Neither switch changes `/v1/search` or `/v1/outreach`. The new table is additive, so the previous build at `645d30e` can run without dropping it.

## Why these choices

A member page has a snapshot date, but individual rows have no update timestamp. The importer reads the date once and uses Pydantic to validate each row independently, so one bad record does not stop the rest of the page. FastAPI uses the same validation library for API inputs and generates interactive docs that reviewers can use without a separate client.

PostgreSQL lets the service save incoming events, rebuild the current records and write the import receipt in one transaction. If the rebuild fails, a retry can safely start over. The trade-off is that a large import makes other writers for that tenant wait.

On a shared workstation, a bookmarked member should still require a fresh sign-in after the session expires. An opaque bearer token maps to a tenant on the server for 15 minutes. The browser keeps it in memory and the database stores only its digest. This adds a database read per request. The demo isolates sandbox users, but a production deployment would also need individual staff accounts and role checks.

## Verify in a browser

The free Render instance sleeps after 15 idle minutes. If the first visit returns a 502, wait about a minute and reload [the admin page](https://sierra-vista-api.onrender.com/). The [hourly check](.github/workflows/render-heartbeat.yml) retries the read-only readiness endpoint during startup. The service can still sleep between checks.

1. Open the [admin page](https://sierra-vista-api.onrender.com/) and choose **Run demo**. A fresh sandbox generates ten members and one claim. Expect nine eligible members, one closed gap and zero additional events on replay. The free instance may need time to wake up.
2. To check the assignment files locally, open the local admin page after setup and click **Start sandbox**. Select all five member pages, recent claims and metadata together. Click **Import files**, then import the same selection again. The second pass should add zero events.
3. To test the API directly, open **API docs**, execute POST `/v1/session` with the optional key omitted, then paste the returned access token into **Authorize**. This is a separate empty sandbox. Execute POST `/v1/demo` with an empty object and POST `/v1/search` with `{}`. Use a returned source and member_key in the **body** of POST `/v1/member`.

No sign-in is needed to create an isolated 15-minute sandbox. Reopening the page creates no access to earlier sessions. Each sandbox allows up to 80 receipts and 2,000 input events. At 100 active sandboxes, new sandbox requests return HTTP 429 until a session expires. Repeated test runs can reach this limit, so use a disposable test database. Never use real personal information.

## Run locally

Use Python 3.12, Docker and a disposable PostgreSQL 16 database. The commands below run in PowerShell from the repository root. The random local database password stays in the process environment. Use an unused port and container name.

```powershell
python -m venv .venv
$py = ".\.venv\Scripts\python.exe"
& $py -m pip install -r requirements-dev.txt
$env:POSTGRES_PASSWORD = & $py -c "import secrets;print(secrets.token_hex(24))"
docker run -d --name vista-pg -e POSTGRES_PASSWORD -p 127.0.0.1:55432:5432 postgres:16-alpine
$env:DATABASE_URL = "postgresql://postgres:$env:POSTGRES_PASSWORD@127.0.0.1:55432/postgres"
docker exec vista-pg pg_isready -U postgres
# Wait until PostgreSQL accepts connections.
& $py -m pytest -q
& $py -m uvicorn main:app --host 127.0.0.1 --port 8000 --no-access-log
```

Alternatively, after database setup, run the application container using Docker Desktop in the same shell. Stop the local Uvicorn process first.

```powershell
docker build -t vista-api .
$env:DATABASE_URL = $env:DATABASE_URL.Replace("127.0.0.1","host.docker.internal")
docker run --rm -e DATABASE_URL -p 127.0.0.1:8000:8000 vista-api
```

In another terminal open [local admin](http://127.0.0.1:8000/) or run

```powershell
.\.venv\Scripts\python.exe verify.py
# Optional. Supply a private directory outside this repository with all seven original exports.
.\.venv\Scripts\python.exe verify.py --folder C:\path\to\exports --samples 200
```

The verifier creates two independent tenants, loads the files in opposite orders, replays each batch, compares every golden record and reports aggregate counts and warm p95. The folder option only accepts a loopback target. The vendor exports and server secrets are excluded from Git and the Docker build. Render provisions the service and its separate database using [render.yaml](render.yaml). The free database is temporary.

## Contract

The upstream GET endpoints describe vendor inputs. This service ingests the exported response objects. No upstream credentials are necessary. Submit JSON bodies, without query strings. Include Content-Length and limit each request to 1 MiB and 1,000 rows.

| Method | Route | Behavior |
| --- | --- | --- |
| GET | `/`, `/admin`, `/docs` | Public status shell and API documentation |
| GET | `/health`, `/ready` | Process health and PostgreSQL schema access |
| POST | `/v1/session` | Fresh sandbox, or persistent tenant with the configured server key in X-API-Key |
| POST | `/v1/ingest` | One vendor page, claims envelope or metadata dictionary per request. X-Source defaults to atlasyn |
| POST | `/v1/member` | Resolve a source and member_key to the current golden record |
| POST | `/v1/search` | Optional care_manager, open_gap, outreach_only, review_only, limit and offset |
| POST | `/v1/outreach` | Enforce eligibility even when the request tries to disable filtering |
| GET | `/today` | Public page shell. Member rows require an active tenant session |
| POST | `/v1/today` | Optional care_manager and open_gap in the body. Returns Pacific date, switches and up to 20 ranked member records with deadline, base score, boost and priority |
| GET, POST | `/v1/today/settings` | Read or update one or both tenant switches |
| POST | `/v1/today/example` | Generate 25 records in a new empty sandbox |
| POST | `/v1/outcomes` | Record member_key, last_contact_at and last_contact_outcome using the source header |
| POST | `/v1/bookmarks`, `/v1/bookmarks/resolve` | Create a stable opaque reference from a lookup and resolve it under the same tenant |
| POST | `/v1/history` | Up to 100 recent event types, source labels and times across linked aliases |
| GET | `/v1/status`, `/metrics` | Tenant counts, freshness in status, Prometheus gauges in metrics |
| GET | `/v1/rejections` | Up to 80 file receipts with row positions and error categories |
| POST | `/v1/demo` | One generated replay check in a fresh sandbox |

All data routes require an expiring bearer token. Only the server decides the tenant. Missing or expired tokens return 401, absent records 404, excluded outcomes 409, invalid envelopes 422 and quota violations 429. The public page keeps its token in memory. App logs contain route names, status and duration, without payloads, headers or paths. Disable proxy access logging and parameter capture before using sensitive workloads.

## Data model and decisions

- **Transactions.** A tenant row lock serializes writers. One transaction writes events, rebuilds that tenant’s projection and records the receipt. Other tenants proceed independently. A canonical JSON digest detects file replays. Per-event uniqueness includes tenant, source, type, source key, UTC event time and normalized content hash. Distinct same-time member payloads are retained and flagged for review. The hash breaks ordering ties deterministically.
- **Identity.** Member pages have a snapshot date and birth year. Full DOB, address, universal IDs and per-row update times are absent. Normalize names and phone digits. Require equal surname, birth year, sex and phone plus an exact first name or direct nickname relation. Only fully connected groups merge. Ambiguous blocks go to review. Every source alias remains searchable. No reliance on phone alone.
- **Time.** Date-only snapshots use midnight UTC. Newer non-null fields prevail. Contact timestamps retain their own chronology. Empty gap lists clear gaps. Claim identity includes code, service and received dates and excludes free-text notes. Only an exact CBP, GSD or EED code after the gap snapshot in the same calendar year closes that gap. Receipt date never determines closure. Unlinked claims wait for their source member.
- **Outreach.** Any opt-out or death blocks outreach across aliases. Explicit channel denial wins. Calls require phone permission, a phone, explicit absence of global opt-out, open gaps and no review flag. Records remain accessible through authorized lookup. No messages are sent. Priority is a documented assumption. Sort by descending risk, then descending gap count, oldest contact with missing dates first, then stable internal key. Default page size is 20, maximum 100.
- **Repair.** Row errors retain file fingerprints and positions only. Fix the quarantined rows in the source and resubmit. Valid events deduplicate. Rejection counts are historical. A transaction failure rolls back both receipt and events.

## Evidence and limits

The local Docker run processed 115 distinct keys and eight claims. Only 65 phones were distinct. There were 15 missing contact dates and 13 opt-outs, including nine with a channel enabled. Three candidate pairs met the match rule, yielding 112 golden records. These are inferred matches without verified ground truth. Four gaps closed and 98 records qualified for outreach. No rows were rejected. Reverse-order ingestion and replay gave identical results.

The 29 PostgreSQL tests include concurrent replay, tenant boundaries, expiry, rollback, eligibility, priority, bookmarks and late claims. Stage 3 adds 11 cases including 30 and 29 days, December 31, rollover, mixed-year ranking across the cutoff, consent and independent switches. Run just these with `python -m pytest -q -k "today or deadline or boost or persistent_flags"`.

Stage 2 warm sequential reads measured 16.66 ms p95 locally over 200 requests. From the test laptop, 40 hosted reads on generated data measured 363.12 ms p95 end to end and 11.66 ms inside the app. The 200 ms end-to-end target remains unmet on that network path. These measurements do not establish performance at production scale.

**Cut list.** Live feed scheduling, streaming, advanced fuzzy matching, a human review UI, per-user roles, full field-level decision history and production load testing are deferred. The deployment accepts incremental files but cannot guarantee the morning freshness SLA. The admin page shows counts and last ingest only.

## Architecture note

For five million members per tenant across 120 feeds, I would partition a durable queue by tenant and source key. Incremental pollers would persist page checkpoints, respect the vendor’s five requests per second and Retry-After, and publish encrypted object references. Track each feed’s event watermark separately from ingestion time. Alert on projected lag before 8:30 AM America/Los_Angeles, accounting for daylight saving.

Workers would batch upserts and acknowledge messages after commit. Per-tenant concurrency caps, bounded queues and connection limits would slow producers under pressure. Retry transient errors with jitter and isolate poison rows for repair. Resolve only affected identity clusters under ordered locks, replacing the demo’s tenant-wide rebuild. Protect consent changes from stale reads.

PostgreSQL gives transactional uniqueness, constraints and indexed lookups. It costs write amplification, index maintenance, migrations and partition tuning. Partition events by tenant and time with a separate deduplication ledger. Keep current member projections on fast storage and archive older events. Measure end-to-end p95 near the intended clients, route reads to a nearby region, and use replicas only where lag is acceptable. Test burst imports, backlog recovery and cross-tenant skew before committing to the latency or freshness targets.

## AI usage note

I used ChatGPT to structure the kickoff questions. I supplied the stakeholder requirements, chose PostgreSQL and set the consent rules and scope for v1. Codex inspected the exports, implemented the backend, wrote the tests and documentation, deployed the service and measured performance. The first AI-generated parser expected flat rows with a due date. It failed on the first supplied member record. Codex replaced it with a parser that reads the paginated response and uses the page's snapshot date.

For Stage 3, Codex interpreted the brief, proposed the calendar and score assumptions, implemented the queue and switches, tested the changes and drafted the change note.
