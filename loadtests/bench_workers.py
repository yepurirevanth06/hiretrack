"""Run the same load test against 1, 2, 4 and 8 worker processes.

    uv run python -m loadtests.bench_workers
    uv run python -m loadtests.bench_workers --workers 8 --users 1000

For each worker count it starts the API (WEB_CONCURRENCY=N, rate limits off,
since every simulated user shares one address), waits until it's healthy,
runs Locust, counts the database connections while the test runs, stops the
API and prints one table. Any DB_POOL_SIZE / DB_MAX_OVERFLOW you set is passed
through, so you can rerun a row with a different pool size.

Locust runs in several processes too: one Python process can't generate much
more than about 1,000 requests a second, and a load generator that's the
bottleneck measures itself, not the API.
"""

import argparse
import csv
import os
import re
import signal
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path

from sqlalchemy import create_engine, text

from app.core.config import settings

RESULTS = Path("loadtests/results")
PORT = 8000


def wait_until_healthy(timeout: float = 120.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(
                f"http://localhost:{PORT}/health", timeout=2
            ) as r:
                if r.status == 200:
                    return
        except OSError:
            pass
        time.sleep(0.5)
    raise RuntimeError("the API didn't become healthy in time")


class ConnectionSampler(threading.Thread):
    """Polls pg_stat_activity to find the most connections the API held."""

    def __init__(self) -> None:
        super().__init__(daemon=True)
        self.engine = create_engine(settings.database_url, pool_size=1)
        self.peak = 0
        self.stopped = threading.Event()

    def run(self) -> None:
        query = text(
            "SELECT count(*) FROM pg_stat_activity "
            "WHERE datname = current_database() AND pid <> pg_backend_pid()"
        )
        with self.engine.connect() as connection:
            while not self.stopped.wait(0.5):
                self.peak = max(self.peak, connection.execute(query).scalar_one())
                # pg_stat_activity is a snapshot taken once per transaction:
                # without ending it, every poll would read the first result.
                connection.rollback()

    def stop(self) -> int:
        self.stopped.set()
        self.join()
        self.engine.dispose()
        return self.peak


def aggregated_row(prefix: Path) -> dict[str, str]:
    with open(f"{prefix}_stats.csv") as f:
        return next(row for row in csv.DictReader(f) if row["Name"] == "Aggregated")


def failure_summary(prefix: Path) -> str:
    with open(f"{prefix}_failures.csv") as f:
        rows = list(csv.DictReader(f))
    summary = []
    for row in rows:
        status = re.search(r"\b([45]\d\d) ", row["Error"])
        reason = status.group(1) if status else row["Error"].split("(")[0]
        summary.append(f"{row['Occurrences']}x {reason} {row['Method']} {row['Name']}")
    return "; ".join(summary) or "-"


def run(workers: int, args: argparse.Namespace) -> dict[str, str]:
    # File names include the pool size and user count, so rerunning one worker
    # count with a different pool doesn't overwrite the earlier run's logs.
    label = f"{workers}w-pool{settings.db_pool_size}+{settings.db_max_overflow}-{args.users}u"
    env = {**os.environ, "WEB_CONCURRENCY": str(workers), "RATE_LIMIT_ENABLED": "false"}
    server = subprocess.Popen(
        [sys.executable, "-m", "fastapi", "run", "app/main.py", "--port", str(PORT)],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=open(RESULTS / f"server-{label}.log", "w"),  # noqa: SIM115
    )
    try:
        wait_until_healthy()
        sampler = ConnectionSampler()
        sampler.start()
        prefix = RESULTS / f"workers-{label}"
        subprocess.run(
            [
                sys.executable, "-m", "locust",
                "-f", "loadtests/locustfile.py",
                "--host", f"http://localhost:{PORT}",
                "--headless", "--only-summary",
                "-u", str(args.users), "-r", str(args.spawn_rate), "-t", args.time,
                "--processes", str(args.locust_processes),
                "--csv", str(prefix),
            ],
            check=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )  # fmt: skip
        peak = sampler.stop()
    finally:
        server.send_signal(signal.SIGINT)
        try:
            server.wait(timeout=30)
        except subprocess.TimeoutExpired:
            server.kill()

    row = aggregated_row(prefix)
    requests = int(row["Request Count"])
    failures = int(row["Failure Count"])
    return {
        "workers": str(workers),
        "req/s": f"{float(row['Requests/s']):.0f}",
        "p50": f"{row['50%']} ms",
        "p95": f"{row['95%']} ms",
        "p99": f"{row['99%']} ms",
        "errors": f"{failures} ({failures / max(requests, 1):.2%})",
        "peak DB connections": str(peak),
        "failure types": failure_summary(prefix),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--workers", type=int, nargs="+", default=[1, 2, 4, 8])
    parser.add_argument("--users", type=int, default=1000)
    parser.add_argument("--spawn-rate", type=int, default=100)
    parser.add_argument("--time", default="60s")
    parser.add_argument("--locust-processes", type=int, default=4)
    args = parser.parse_args()

    RESULTS.mkdir(parents=True, exist_ok=True)
    per_worker = settings.db_pool_size + settings.db_max_overflow
    print(
        f"{args.users} users for {args.time}, pool {settings.db_pool_size}"
        f"+{settings.db_max_overflow} = {per_worker} connections per worker\n"
    )
    rows = []
    for workers in args.workers:
        print(f"running {workers} worker(s)...", flush=True)
        rows.append(run(workers, args))

    headers = list(rows[0])
    lines = [
        "| " + " | ".join(headers) + " |",
        "|" + "---|" * len(headers),
        *("| " + " | ".join(row[h] for h in headers) + " |" for row in rows),
    ]
    table = "\n".join(lines)
    with open(RESULTS / "workers.md", "a") as f:  # every run, newest last
        f.write(
            f"\n{args.users} users, pool {settings.db_pool_size}+{settings.db_max_overflow}\n\n"
        )
        f.write(table + "\n")
    print("\n" + table)


if __name__ == "__main__":
    main()
