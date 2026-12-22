# Load tests

Locust scenarios for HireTrack (`locustfile.py`): anonymous visitors browse,
page through and search jobs (60% of users), candidates check applications and
job matches (30%), recruiters review ranked applicants (10%). Nothing calls
Claude, so load tests are free.

## Running

```bash
uv run python -m scripts.seed_load_users        # once: test accounts and data
uv run fastapi run app/main.py                  # production mode, no auto-reload
uv run locust -f loadtests/locustfile.py --host http://localhost:8000 \
    --headless -u 300 -r 50 -t 60s --csv loadtests/results/run
```

`-u` is the number of simulated users, `-r` how many start per second, `-t`
how long to run. Leave out `--headless` to get Locust's web UI with live
charts at http://localhost:8089. `LoginStorm` (run it alone by adding
`LoginStorm` at the end of the command) only signs in, to show what password
hashing costs.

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

To compare on your own machine, start the API with `CACHE_ENABLED=false uv run
fastapi run app/main.py` for the first run. Responses carry an `X-Cache`
header (`HIT` or `MISS`), and `redis-cli info stats` shows Redis's counters.
