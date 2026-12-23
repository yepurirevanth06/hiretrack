# HireTrack

![CI](https://github.com/yepurirevanth06/hiretrack/actions/workflows/ci.yml/badge.svg)

A backend for a multi-company hiring platform: companies post jobs, candidates keep a resume library and apply, and recruiters move applications through a hiring pipeline.

Built with **Python, FastAPI, PostgreSQL, SQLAlchemy 2.0 and Alembic**, with a focus on correctness under concurrency and performance at scale.

## Features

- Companies, jobs, candidates, resumes and applications (15 REST endpoints)
- Each application keeps a snapshot of the exact resume it was submitted with
- Application pipeline as a state machine: applied, screening, interview, offer, hired, rejected, withdrawn
- Closing a job rejects every active application in a single transaction
- Cursor (keyset) pagination with an optional total count
- Consistent JSON error responses (400, 404, 409, 422, 503)

## Architecture

```
Request -> Route (HTTP only) -> Service (business rules, transactions) -> Repository (queries) -> PostgreSQL
```

| Layer | Folder | Responsibility |
|---|---|---|
| Schemas | `app/schemas/` | Request and response validation (Pydantic) |
| Routes | `app/api/routes/` | HTTP: parse the request, call a service, return a response |
| Services | `app/services/` | Business rules and transaction boundaries |
| Repositories | `app/repositories/` | Database queries |
| Models | `app/models/` | SQLAlchemy tables, constraints and indexes |

## Key design decisions

- **Duplicate applications are blocked by a database unique constraint**, not only an application check, so concurrent requests cannot create duplicates.
- **Status changes lock the row** (`SELECT ... FOR UPDATE`) so two recruiters cannot overwrite each other's changes.
- **Applying takes a shared lock on the job** (`FOR SHARE`), so an application cannot slip in while the job is being closed.
- **Status updates and job closing are idempotent**, so retried requests are safe.
- **Business rules live in pure functions where possible** (the state machine), so they can be unit tested without a database.

## Security

- **Password storage:** Argon2 hashing via `pwdlib`; plain passwords are never stored or logged.
- **Authentication:** short-lived JWT access tokens (HS256, 15 min expiry). Tokens require `exp` and `sub`, carry a `type: access` claim, and are decoded against an explicit algorithm allow-list.
- **User enumeration protection:** login returns the same error for an unknown email and a wrong password, and verifies against a dummy hash when the user doesn't exist, so response timing doesn't reveal which emails are registered.
- **Role-based access:** candidate and recruiter roles are enforced through FastAPI dependencies (`CurrentUser`, `CurrentRecruiter`, `CurrentCandidate`).
- **Multi-tenancy:** recruiters are scoped to their own company via `company_id`; database check constraints guarantee every recruiter has a company and every candidate has a profile.
- **IDOR prevention:** identity always comes from the token, never from the request body. Candidates use `/me` routes, and `candidate_id` was removed from the apply payload.
- **Visibility policy:** 404 when the caller can't see a resource (so its existence isn't leaked), 403 when they can see it but aren't allowed to act on it. Draft and closed jobs are hidden from the public.
- **Workflow permissions:** only the candidate can withdraw an application; only the company's recruiter can move it through screening, interview, offer, hired, or rejected.
- **Refresh tokens:** 7-day opaque tokens stored only as SHA-256 hashes. Every refresh rotates the token, and replaying an already-used token revokes that whole session (token family), which shuts out a thief who copied it.
- **Logout:** `/auth/logout` ends one session, `/auth/logout-all` ends every session for the user. A row lock on the token prevents two simultaneous refreshes from both succeeding.
- **Audit log:** logins, logouts, token reuse, application status changes and job closures are written to `audit_events` in the same transaction as the change, so a change is never saved without its audit row. A database trigger rejects any UPDATE or DELETE, making the log append-only. `GET /applications/{id}/history` shows an application's timeline.
- **Error contract:** 401 responses include a `WWW-Authenticate: Bearer` header.
- **Row-level security:** every request runs as a restricted `hiretrack_app` database role with the user's company or candidate id set for that transaction. A PostgreSQL policy on `applications` hides other tenants' rows, so a missing permission check in Python still can't leak data.
- **Least privilege:** the app role can't update or delete audit rows, can't truncate tables and isn't a table owner, so it can't switch RLS off.
- **CORS and security headers:** only configured browser origins may call the API, and every response sets `X-Content-Type-Options`, `X-Frame-Options`, `Content-Security-Policy`, `Referrer-Policy`, `Cache-Control: no-store` and `Strict-Transport-Security`.
- **OWASP review:** see [docs/security-review.md](docs/security-review.md) for what is covered and what is still missing.

## AI

- **Resume parsing:** `POST /me/resumes/{id}/parse` takes a PDF or text resume, and a background worker uses Claude (`claude-haiku-5-5`) with structured outputs to extract skills, experience and education into a validated schema (see [Background jobs](#background-jobs)).
- **Provider interface:** services depend on a small `LLMClient` protocol, not the SDK. Tests use a deterministic `FakeLLM`, so CI needs no API key and costs nothing; one test runs the real SDK against a mocked HTTP transport.
- **Never trust model output:** results are normalized (deduplicated skills, clamped numbers, length limits) before they are stored.
- **No paying twice:** results are cached by a SHA-256 hash of the resume text plus model and prompt version, so identical text never reaches the LLM again.
- **No database connection held during the LLM call:** the transaction is committed before the call, so slow AI requests can't exhaust the connection pool or hold row locks.
- **Failure handling:** timeouts, rate limits and outages return 503; incomplete or invalid answers return 502; token usage and latency are recorded in the audit log.
- **Semantic job search:** `GET /jobs/search?q=...` finds open jobs by meaning, not keywords ("python apis" finds a "FastAPI Engineer" posting). Job text is embedded locally with `BAAI/bge-small-en-v1.5` (fastembed, 384 dimensions, no API cost) and stored in PostgreSQL with **pgvector**.
- **HNSW index, partial on open jobs:** only searchable rows are indexed, which keeps the graph small and avoids the filtered-search problem where most nearest neighbours are thrown away afterwards. The query sends `status = 'open'` as a literal so the planner can always match the partial index.
- **Measured, not assumed:** `scripts/vector_benchmark.py` compares HNSW against an exact scan and reports latency and recall@10 at different `ef_search` values; `scripts/embed_jobs.py` backfills embeddings in batches and can rebuild the index once at the end.
- **Candidate-job matching:** a parsed resume is embedded too, so `GET /me/job-matches` recommends open jobs and `GET /jobs/{id}/applications/ranked` orders a job's applicants for its recruiter. Retrieval runs in two stages: the HNSW index fetches a candidate pool by meaning, then each result is re-scored as `0.7 x similarity + 0.3 x skill coverage`.
- **Explainable, human in the loop:** every match lists the skills the candidate has and the ones the job asks for that the resume doesn't, using a deterministic skills vocabulary with aliases (`Postgres` = `PostgreSQL`, `k8s` = `Kubernetes`). Ranking never changes an application; unparsed applicants are listed last, not hidden. Only the work goes into the profile embedding (summary, skills, experience), not names, emails or schools.
- **Prompt-injection defenses:** resumes are untrusted text sent to an LLM, so parsing is layered: suspicious instructions are detected and flagged (never silently blocked), `<resume>` delimiters and invisible characters are neutralized, emails, phones and URLs are redacted before the call, and every skill the model returns must appear in the resume outside the flagged sentences. Suspicious uploads get their own audit event and a `flagged` marker in the recruiter's ranking. A demo attack lives in `scripts/samples/injected_resume.txt`; `GUARDRAILS_ENABLED=false` shows what it does without the defenses.
- **Evals:** `evals/` measures parsing (skill precision/recall/F1, injected skills leaked, attacks flagged) and matching (nDCG@5, precision@3, MRR across semantic-vs-skills weights) against hand-labeled data. The parsing and matching pipelines run without a database, so the evals exercise exactly the production code; `tests/test_evals.py` runs them offline in CI as a regression gate. See [evals/README.md](evals/README.md).
- **Math in code, not in the model:** the first real eval run showed years of experience off by 2.4 years on average, because the model can't measure "2021 to present" without knowing today's date. Claude now only extracts the job dates; `app/ai/experience.py` computes the total (overlapping jobs counted once), and a CI eval gate keeps the error at zero. `scripts/recompute_years.py` fixes stored profiles without calling the model again.

## Performance under load

Load tested with Locust (`loadtests/`). At 300 simulated users the first run
collapsed to 4 req/s with 27% errors and a 31.7 s p95: a deadlock between the
worker thread pool and the database connection pool, made worse by sign-ins
holding a connection during password hashing. Admission control capped at the
pool size, releasing the connection before slow work, a bulkhead for Argon2
and fail-fast 503s took it to 180 req/s with 0.5% errors and a 1.8 s p95. Full
story in [docs/performance.md](docs/performance.md) and
[loadtests/README.md](loadtests/README.md).

**Worker processes:** `WEB_CONCURRENCY=4 uv run fastapi run app/main.py` runs 4
processes, one per core. Each has its own connection pool, so at startup every
worker checks that workers x pool size fits in Postgres's `max_connections`
and logs numbers that would fit if it doesn't; "too many clients" returns 503,
not 500. Password-hashing slots are split across workers, and rate limits are
shared through Redis, so 4 workers still allow exactly 5 guesses per account.
On an M4 MacBook Air, 4 workers raised the ceiling from 597 to 1,065 req/s at
3,000 users with errors down from 4.7% to 0.4%, and cut p95 from 780 ms to
220 ms at 1,000 users. `uv run python -m loadtests.bench_workers` measures 1,
2, 4 and 8 workers in one go.

## Caching

Redis caches what most visitors ask for and what's the same for everyone:
anonymous job lists and job pages, search results, and the embedding of each
search query (`app/core/cache.py`). At 300 simulated users it cut p50 latency
from 470 ms to 25 ms and raised throughput by 37%; at 1,000 users on an M4
MacBook Air it raised throughput 1.8x (390 to 700 req/s) and cut p50 latency
5x (1.3 s to 260 ms), with no errors.

- **Cache-aside with a TTL** (30 s for jobs, 1 day for query embeddings).
- **Invalidation by generation:** creating or closing a job bumps a counter
  that is part of every jobs key, so every cached list goes stale in one O(1)
  `INCR`, and a closed job disappears immediately.
- **Stampede protection:** when a hot entry expires, one request recomputes
  it under a short Redis lock; the others wait for its result instead of all
  hitting Postgres.
- **Fail open:** Redis errors count as misses, with 200 ms timeouts, so the API
  keeps working (slower) without Redis. `/health` reports the cache but never
  fails because of it.
- **Never cached:** anything that depends on who is asking (a recruiter's own
  drafts, applications, matches), so one user's data can't leak to another.
  Responses carry `X-Cache: HIT` or `MISS`.

## Rate limiting

Limits live in Redis (`app/core/rate_limit.py`), so every worker process
shares one count; an in-memory counter would give each process its own
budget.

| Limit | Stops | When Redis is down |
|---|---|---|
| 20 sign-ins per minute per address | password spraying (one address, many accounts) | allow |
| 5 sign-ins per 15 minutes per account, cleared by a success | brute force and credential stuffing on one account | allow |
| 10 new accounts per hour per address | bulk fake sign-ups | allow |
| 10 AI resume parses per hour per user | runaway AI spend | refuse (503) |

- **Sliding window** in a Redis sorted set: a fixed window that resets on the
  minute lets a client send double the limit across the boundary.
- **Atomic:** a Lua script counts and adds in one step, so 30 simultaneous
  requests against a limit of 5 let exactly 5 through.
- **Reserve before checking the password:** each sign-in takes an account
  slot before Argon2 runs. Checking "fewer than 5 failures?" first and counting
  the failure afterwards let 13 of 20 simultaneous guesses through in a load
  test. A locked account costs no hashing time, and unknown emails lock the
  same way, so a 429 never reveals which emails exist.
- **429 with `Retry-After`** and `RateLimit-Limit` / `RateLimit-Remaining`
  headers, so clients know when to come back.
- Load tests send everything from one address, which looks like an attack:
  run capacity tests with `RATE_LIMIT_ENABLED=false`.

## Performance

Measured locally on **1,000,000 jobs and 300,050 applications** using `EXPLAIN ANALYZE`.

| Problem | Before | After | Fix |
|---|---|---|---|
| Latest jobs query | 32 ms (full scan + sort) | 0.05 ms (backward index scan) | Composite index matching the `ORDER BY` |
| Page at position 90,000 | 126 ms (sort spilled to disk) | 0.04 ms | Cursor pagination instead of `OFFSET` |
| Candidate's applications | 56 queries, ~22 ms | 2 queries, ~7 ms | Eager loading (fixed N+1) |
| First page of open jobs | ~10 ms | ~5 ms | Total count made opt-in |

## Background jobs

Resume parsing waits seconds for an LLM, and the LLM can be down. So the
upload only checks the file and queues a task: `POST /me/resumes/{id}/parse`
answers `202 Accepted` in about 15 ms with a task to poll at `GET /tasks/{id}`,
and a separate worker process (`uv run python -m app.worker`) does the parsing.

- **Postgres is the queue** (`app/tasks/queue.py`). The task is inserted in the
  same transaction as the request's other writes, so there's no window where
  the database and a separate broker disagree (work lost, or work for data that
  was rolled back). Workers claim tasks with `FOR UPDATE SKIP LOCKED`, so many
  workers take different tasks without blocking each other.
- **At-least-once delivery:** a claim is a lease. If a worker crashes, its lease
  expires and another worker takes the task, so handlers are idempotent
  (re-parsing replaces the one profile). A worker that lost its lease can't
  overwrite the new owner's result.
- **Retries with exponential backoff and full jitter** (up to 5, 10, 20, 40 s,
  capped at 10 minutes). Errors retrying can't fix, such as a resume deleted
  while queued, go straight to the dead-letter state.
- **Dead letters:** after 5 attempts a task is `dead` and keeps its input;
  `uv run python -m app.worker retry-dead` requeues them once the cause is
  fixed. A task whose worker dies on every attempt (a poison message) ends up
  dead too, because crashed attempts count.
- **Idempotency-Key header:** a client that retries a timed-out upload gets the
  same task back instead of paying for a second parse (`INSERT ... ON CONFLICT`).
- **Graceful shutdown:** on SIGTERM a worker finishes the task in hand, then
  exits. Resume text is deleted from the task once it succeeds.

Tested end to end with a wrong API key on the worker: the upload was accepted,
failed 4 times with growing waits, and succeeded on attempt 5 once a worker
with a working key started. Before, that outage was a 503 the user had to
retry by hand. `uv run python -m scripts.parse_demo` shows the timing against
a running API and worker.

## File uploads

Resume files go straight from the browser to S3-compatible object storage
(SeaweedFS locally, since MinIO's community edition was archived in 2026; AWS
S3 in production, by changing settings only). They never pass through the
API, so a slow upload doesn't hold an API worker.

1. `POST /me/resumes/uploads` creates a pending resume and returns a
   **presigned POST**: a signed form, valid 10 minutes, that storage itself
   enforces. It allows exactly one key (random, chosen by the server under the
   candidate's prefix), exactly the declared content type, and 1 byte to 2 MB.
   Tested against SeaweedFS: a bigger file gets `EntityTooLarge`, another key
   or type gets `AccessDenied`.
2. The browser posts the file to storage.
3. `POST /me/resumes/{id}/complete`: the API reads the object back and
   **verifies it instead of trusting the client**: the content matches its type
   (a "PDF" must start with `%PDF-`, text must be UTF-8 with no binary), it's
   readable, and the server computes the SHA-256 itself. Rejected files are
   deleted. A file already in the library returns 409 with the existing
   resume. Then parsing is queued; the worker reads the file from storage, so
   no resume text sits in the task queue. Repeating the call returns the same
   task.

Downloads (`GET /me/resumes/{id}/file`, and `GET /applications/{id}/resume/file`
for the job's recruiters) redirect to a presigned GET that expires in 5
minutes and forces `Content-Disposition: attachment`, so an uploaded file is
never rendered inline. The bucket stays private. Resumes registered through
the old metadata-only endpoint (now deprecated) can't be downloaded: their key
came from the client, and handing out a link for a client-chosen key could
expose someone else's file. A test proves that attack fails.
`python -m app.worker cleanup-uploads` removes uploads started a day ago and
never completed.

## Notifications

Recruiters are told when someone applies; candidates when their application
moves (including the rejections a closed job causes). Every notification lands
in an in-app inbox (`GET /me/notifications`) and is emailed unless the user
turned that kind off (`PUT /me/notification-preferences`).

- **Created with the change, sent later:** the notification and its email task
  are inserted in the same transaction as the status change, so a rolled-back
  change notifies nobody and a committed one can't lose its email. Closing a
  job with 500 applicants queues 500 emails instead of sending them while the
  recruiter waits.
- **One notification per event:** a unique `(user, dedupe_key)` such as
  `application:12:status:interview`, inserted with `ON CONFLICT DO NOTHING`.
- **At-least-once email, honestly:** SMTP can't be made idempotent, so a worker
  that sends and crashes before recording it will send again on retry. Each
  attempt is recorded first (`sending`), retries reuse the same `Message-ID`,
  and a resend after an unfinished attempt is logged. Mail server answers are
  sorted by SMTP code: 4xx and connection errors retry with backoff, 5xx and
  refused recipients fail for good.
- **Unsubscribe without signing in:** every email has a link signed with
  HMAC-SHA256 (changing the user or kind in it breaks the signature) and RFC
  8058 one-click headers (`List-Unsubscribe`, `List-Unsubscribe-Post`), which
  Gmail and Yahoo require. The link opens a page with a button; only a POST
  unsubscribes, because mail security scanners open every link in an email.
  Preferences are checked again at send time, so unsubscribing stops emails
  already queued.
- **Other people's text can't inject anything:** HTML templates autoescape
  (a job title containing a link arrives as text), and line breaks are removed
  from headers (a name can't add a `Bcc:`).

Locally, emails go to Mailpit (in docker-compose; inbox at
http://localhost:8025). `uv run python -m scripts.notify_demo` runs the whole
flow. Running it against a real SMTP server caught a bug the unit tests
couldn't: Python's email library RFC 2047-encoded the long `List-Unsubscribe`
URL, which mail apps don't recognize. Headers now fold at SMTP's 998-character
limit, and a test checks the raw bytes.

## Running locally

Requirements: Docker and [uv](https://docs.astral.sh/uv/).

```bash
docker compose up -d
cp .env.example .env
uv sync
uv run alembic upgrade head
uv run fastapi dev app/main.py
uv run python -m app.worker        # in a second terminal: background tasks
uv run python -m scripts.parse_demo   # uploads a resume through storage, end to end
uv run python -m scripts.notify_demo  # emails, then open http://localhost:8025
```

API docs: http://localhost:8000/docs

## Tests

```bash
docker compose exec db psql -U hiretrack -d hiretrack -c "CREATE DATABASE hiretrack_test;"
uv run pytest --cov=app
```

377 unit and integration tests run against an isolated PostgreSQL database. Each test runs inside a transaction that is rolled back afterwards, and anything a request doesn't commit is discarded, just like in production. CI runs linting, migrations, a migration drift check and the full test suite on every push and pull request.

## Roadmap

- [x] Stage 1: Core API, data modeling, testing, query performance
- [x] Stage 2: Security: authentication, authorization, multi-tenancy, refresh token rotation, audit log, row-level security, CORS, security headers
- [x] Stage 3: AI: resume parsing with Claude, semantic search with pgvector, candidate matching, prompt injection defenses, evals
- [x] Stage 4: Performance under load: load testing, deadlock and overload fixes, Redis caching, rate limiting, multiple workers ([write-up](docs/performance.md))
- [ ] Stage 5: Background jobs, file uploads and notifications (in progress). Done: Postgres job queue with retries, leases and dead letters; direct-to-storage uploads with presigned URLs; email and in-app notifications with signed one-click unsubscribe
- [ ] Stage 6: Observability, microservices and event streaming
- [ ] Stage 7: Scaling and cloud deployment
