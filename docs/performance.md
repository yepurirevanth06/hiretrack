# Performance under load (Stage 4)

How HireTrack went from collapsing at 300 users to serving over 1,000
requests a second at 3,000, one measured problem at a time. Every number comes from a
Locust run (`loadtests/`); "Mac" means an M4 MacBook Air (10 cores) running the
API, Postgres, Redis and Locust together, and "sandbox" a 2-core Linux VM.

| Day | Problem found | Fix | Result |
|---|---|---|---|
| 17 | Deadlock: threads waiting for connections held by requests waiting for threads | Admission control, release the connection before Argon2, a hashing bulkhead, fail-fast 503s | 4 -> 180 req/s (sandbox); 255 req/s, 97 ms p95, 0.01% errors at 300 users (Mac) |
| 18 | Every page view queried Postgres | Redis cache-aside with generation invalidation and stampede locks | 390 -> 700 req/s, p50 1.3 s -> 260 ms at 1,000 users (Mac) |
| 19 | Password guessing was only limited by Argon2's speed | Redis sliding-window rate limits, reserved atomically | 5 of 3,025 attack guesses checked; the rest refused in 4 ms (Mac) |
| 20 | One Python process uses one core | Multiple workers, with pools and hashing slots budgeted per worker | p95 780 -> 180 ms at 1,000 users; 597 -> 1,065 req/s and errors 4.7% -> 0.4% at 3,000 users (Mac) |

**A caveat on Days 17 and 18.** Those runs used a single Locust process. On
Day 20, the same one-worker server that measured a 260 ms p50 on Day 18
measured 6 ms once Locust ran in 4 processes: one Python process generating
700 requests a second was saturated and timing its own queue. The before and
after comparisons hold (both sides had the same handicap), but their absolute
latencies are inflated. Lesson: check that the load generator isn't the
bottleneck before trusting its numbers.

## Day 17: the deadlock

At 300 users the API did 4 requests a second with 27% errors and a 31.7 s
p95. It wasn't slow, it was stuck. A py-spy thread dump and
`pg_stat_activity` showed sign-ins holding a database connection through
~0.5 s of password hashing, and finished requests holding their connection
while they waited for a thread to serialize the response, while every thread
waited for a connection.

- **Admission control:** at most pool-size requests run at once; the rest wait
  on the event loop, holding nothing, then get 503 + Retry-After.
- **No connection during slow work:** sign-in commits before checking the
  password.
- **Bulkhead:** a fixed number of password hashes at once, so a sign-in storm
  can't starve other requests.
- **Fail fast:** a 5 s pool timeout and a 503 instead of a 30 s wait and a 500.

On the Mac at 1,000 users a single process topped out around 425 req/s with
a 1.1 s p50, still with almost no errors: queueing, not failing.

## Day 18: caching

Anonymous job lists, job pages, search results and query embeddings are
cached in Redis. Writes bump a generation number that is part of every key,
so one `INCR` makes all old entries unreachable; a short `SET NX` lock lets one
request rebuild an expired entry while the others wait; Redis errors count as
misses (fail open).

| 1,000 users (Mac) | Cache off | Cache on |
|---|---|---|
| Throughput | ~390 req/s | ~700 req/s |
| p50 / p95 / p99 | 1.3 s / 2.6 s / 3.2 s | 260 ms / 1.2 s / 1.9 s |
| Errors | 0 | 0 |

Endpoints that are never cached (`/me/applications`) also went from 1.3 s to
260 ms: cached requests give back their connection and concurrency slot
almost at once, so everything else spends less time queued.

## Day 19: rate limiting

Sliding-window limits in a Redis sorted set, updated by one Lua script so
"count, then add" can't race. The first version checked "fewer than 5
failures?" before hashing and recorded the failure after; 20 simultaneous
guesses all passed the check, and 13 were checked instead of 5. Taking the
slot atomically before hashing fixed it.

| 20 attackers, 20 s, one account (Mac) | Count | p50 |
|---|---|---|
| Guesses checked (401) | 5 | 167 ms |
| Guesses refused (429) | 3,020 | 4 ms |

## Day 20: worker processes

Python runs one thread of Python code at a time per process (the GIL), so one
API process uses about one core no matter how many the machine has.
`WEB_CONCURRENCY=N uv run fastapi run app/main.py` starts N processes, and the
app reads the same variable to budget what each one gets:

- **Database connections:** each worker has its own pool, so the API can
  open workers x (pool_size + max_overflow) connections. At startup every
  worker compares that with Postgres's `max_connections` and logs an error
  with numbers that fit if it doesn't. When Postgres does refuse ("too many
  clients"), the API answers 503 + Retry-After instead of 500.
- **Password hashing slots:** "half the cores" per worker would let 8 workers
  run 40 Argon2 hashes at once on 10 cores, so the slots are split across
  workers.
- **Rate limits:** already shared, because they live in Redis. With 4 workers
  the password-guessing test still let exactly 5 guesses through; an
  in-memory limiter would have allowed up to 4 x 5 = 20.

Measure with one command (rate limits off, since all simulated users share one
address; Locust itself runs in 4 processes so it isn't the bottleneck):

```bash
uv run python -m loadtests.bench_workers                  # 1, 2, 4, 8 workers
DB_POOL_SIZE=4 DB_MAX_OVERFLOW=4 uv run python -m loadtests.bench_workers --workers 8
```

**1,000 users** (Mac, default pool of 15 per worker):

| Workers | Throughput | p50 | p95 | p99 | Errors | Peak DB connections |
|---|---|---|---|---|---|---|
| 1 | 779 req/s | 6 ms | 780 ms | 1,200 ms | 0 | 14 |
| 2 | 818 req/s | 3 ms | 290 ms | 680 ms | 1 | 21 |
| 4 | 826 req/s | 2 ms | 220 ms | 530 ms | 0 | 47 |
| 8 | 820 req/s | 2 ms | 180 ms | 560 ms | 0 | 56 |

Throughput is flat because it's set by the users, not the server: each one
waits 1 to 3 s between actions, so 1,000 of them ask for about 800 requests a
second, and even one worker keeps up. The workers show up in the tail: p95
fell 4.3x, most of it by 4 workers.

**3,000 users**, to find the ceiling:

| Workers | Throughput | p50 | p95 | Errors | Peak DB connections |
|---|---|---|---|---|---|
| 1 | 597 req/s | 2.6 s | 8.4 s | 4.74% | 13 |
| 4 | 1,065 req/s | 830 ms | 6.6 s | 0.36% | 43 |
| 8 | 1,039 req/s | 730 ms | 6.2 s | 0.03% | 87 |

- **One worker** fell over: 1,323 connection resets (mostly sign-ins while
  3,000 users started) because one event loop couldn't accept connections fast
  enough, plus 503s from admission control shedding load.
- **Four workers** nearly doubled throughput and turned almost every failure
  into a deliberate 503 with Retry-After.
- **Eight workers** added no throughput: the API, Postgres, Redis and Locust
  share the same 10 cores, so the machine, not Python, is now the limit. The
  next step is more machines, not more processes.
- **Eight workers at the default pool peaked at 87 connections**, exactly the
  room Postgres had after its reserved slots and headroom. At startup each of
  the 8 workers had logged `8 workers x 15 connections = 120, but Postgres has
  room for 87 ... at most 10 per worker`. Rerun at 1,000 users with that
  advice (`DB_POOL_SIZE=4 DB_MAX_OVERFLOW=6`, 80 in total): 815 req/s, p95
  250 ms, 49 connections at peak, 1 error. The same speed with room to spare.

Recommended for this machine: 4 workers with the default pool (60
connections), or 8 workers with 10 connections each.

What the load tests found along the way:

1. **The connection monitor lied** (sandbox). `pg_stat_activity` is a snapshot taken once
   per transaction, so a sampler that never ended its transaction kept
   reporting the first value. Ending the transaction after each poll fixed it.
2. **"Too many clients" came back as 500s** (sandbox). With Postgres limited to 15
   connections, 4 workers produced 72 errors with tracebacks. The handler
   matched the SQLSTATE code 53300, but when Postgres refuses at connect time
   psycopg raises a plain `OperationalError` with no code, only the message.
   Matching the message too turned all of them into 503s with Retry-After.
3. **Reruns overwrote their own logs.** The fitting 8-worker run wrote the same
   log file as the oversized one, wiping its warning. Result files now carry
   the worker count, pool size and user count.
4. **The load generator was the bottleneck** on Days 17 and 18 (see the
   caveat at the top).

## What's next

- **PgBouncer** between the workers and Postgres, so hundreds of client
  connections share a few dozen real ones (Stage 7).
- **Moving slow work out of requests** (resume parsing, notifications) to a
  job queue (Stage 5).
- **Metrics and tracing** instead of reading Locust tables and thread dumps
  (Stage 6).
