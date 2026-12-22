# Load tests

Locust scenarios for HireTrack (`locustfile.py`): anonymous visitors browse,
page through and search jobs (60% of users), candidates check applications and
job matches (30%), recruiters review ranked applicants (10%). Nothing calls
Claude, so load tests are free.

## Running

```bash
uv run python -m scripts.seed_load_users        # once: test accounts and data
RATE_LIMIT_ENABLED=false uv run fastapi run app/main.py   # no auto-reload
uv run locust -f loadtests/locustfile.py --host http://localhost:8000 \
    --headless -u 300 -r 50 -t 60s --csv loadtests/results/run
```

`-u` is the number of simulated users, `-r` how many start per second, `-t`
how long to run. Leave out `--headless` to get Locust's web UI with live
charts at http://localhost:8089.

Every simulated user shares one address, so with rate limits on, the
per-address sign-in limit (20 a minute) turns most candidate and recruiter
sign-ins into 429s. That's why capacity tests run with
`RATE_LIMIT_ENABLED=false`.

`scenarios.py` holds single-purpose runs, chosen by name at the end of the
command: `LoginStorm` only signs in, to show what password hashing costs;
`PasswordGuesser` attacks one account, to show the rate limits working.

```bash
uv run locust -f loadtests/scenarios.py --host http://localhost:8000 \
    --headless -u 20 -r 20 -t 20s PasswordGuesser
```

## What to read

- **Requests/s**: throughput. With fixed think time between requests, this
  should grow with the number of users until something saturates.
- **p50 / p95 / p99**: half, 95% and 99% of requests were faster than this.
  Users notice the tail (p95, p99), not the average.
- **Failures**: anything that isn't a 2xx. A few 503s on sign-in under a burst
  are by design (see below); failures anywhere else are a bug.

## What the first run found (Day 17)

300 users against one API process with the default settings:

| | Before | After |
|---|---|---|
| Throughput | 4.0 req/s | 179.8 req/s |
| Failed requests | 27% | 0.5% (sign-in 503s only) |
| p50 / p95 latency | 1.6 s / 31.7 s | 0.2 s / 1.8 s |

(Measured on a 2-core cloud machine running Locust, the API and Postgres side
by side; your own numbers will differ, and should be recorded here.)

The API wasn't slow, it was **stuck**. A thread dump (py-spy) and
`pg_stat_activity` showed:

1. Sign-ins held a database connection while Argon2 checked the password
   (~0.5 s of CPU each), so a burst of sign-ins used up all 15 connections.
2. Sync endpoints need a worker thread to run *and* to serialize their
   response. Requests that had finished their query held their connection
   while waiting for a thread to serialize; every thread was held by a request
   waiting for a connection. Nothing moved until the 30 second pool timeout,
   which surfaced as 500 errors.

The fixes:

- **Admission control** (`ConcurrencyLimit` in `app/core/middleware.py`): at
  most as many requests in flight as there are connections; the rest wait on
  the event loop, holding nothing, or get 503 + Retry-After after 10 s.
- **No connection during slow work**: sign-in ends its transaction before
  checking the password (the same rule as the Claude call on Day 12).
- **A bulkhead for password hashing**: at most half the CPU cores hash at
  once, so a sign-in storm can't starve everything else; extra sign-ins get a
  quick 503 + Retry-After.
- **Fail fast**: pool timeout 30 s -> 5 s, and pool exhaustion returns 503
  with Retry-After instead of a 500.

## Day 18: Redis caching

Same 300 users, the same code with `CACHE_ENABLED=false` and `true`, on the
same 2-core machine:

| | Cache off | Cache on |
|---|---|---|
| p50 latency | 470 ms | 25 ms |
| p95 latency | 2.6 s | 1.4 s |
| Throughput | 151 req/s | 206 req/s |

On an M4 MacBook Air at 1,000 users: throughput 390 -> 700 req/s, p50 1.3 s
-> 260 ms, p95 2.6 s -> 1.2 s, 0 errors either way. Endpoints that are never
cached (`/me/applications`) also dropped from 1.3 s to 260 ms: cached requests
return their connection and concurrency slot almost at once, so the rest
spend less time queued.

To compare on your own machine, start the API with `CACHE_ENABLED=false uv run
fastapi run app/main.py` for the first run. Responses carry an `X-Cache`
header (`HIT` or `MISS`), and `redis-cli info stats` shows Redis's counters.

## Day 19: rate limiting

`PasswordGuesser`: 20 attackers guessing one account's password for 20 s.

| | Guesses checked | Refused (429) | 429 latency (p50) |
|---|---|---|---|
| First version: check failures, then count them | 13 (and 6 x 503) | the rest | 5 ms |
| Final: reserve a slot before hashing | 5 | 2,967 | 6 ms |

The first version checked "fewer than 5 failures?" before Argon2 and counted
the failure after it. All 20 opening guesses passed the check while the
first hashes were still running, so 13 were checked instead of 5. Taking the
slot atomically before hashing (and giving it back on success) closes that
check-then-act race.

## Day 20: worker processes

```bash
uv run python -m loadtests.bench_workers              # 1, 2, 4 and 8 workers
uv run python -m loadtests.bench_workers --workers 8 --users 1000 --time 60s
```

It starts the API once per worker count (`WEB_CONCURRENCY=N`, rate limits
off), runs Locust in 4 processes, samples `pg_stat_activity` for the peak
number of connections, and adds a table to `loadtests/results/workers.md`.
Server output for each run is in `loadtests/results/server-<workers>w-pool<size>+<overflow>-<users>u.log`; look there
for the startup line `connection pools don't fit in Postgres` when
workers x (DB_POOL_SIZE + DB_MAX_OVERFLOW) is more than Postgres allows.

Two things it caught: a sampler that never ended its transaction kept reading
the same `pg_stat_activity` snapshot, and "too many clients" errors came back
as 500s because psycopg gives no SQLSTATE when the refusal happens at connect
time. Details in [docs/performance.md](../docs/performance.md).
