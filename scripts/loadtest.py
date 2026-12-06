"""Read-only load test for a running API: concurrent authenticated GETs of the
dashboard's endpoints for a fixed time; prints throughput, latency percentiles
and errors per endpoint. Places no orders and changes nothing.

    python scripts/loadtest.py --url http://127.0.0.1:8000 --user viewer \
        --concurrency 8 --seconds 30        # the password is prompted for

Results depend entirely on the machine, the database size and what else runs;
measure on the hardware you deploy to.
"""

from __future__ import annotations

import argparse
import getpass
import statistics
import threading
import time
from collections import defaultdict

import httpx

PATHS = [
    "/api/v1/trading/status",
    "/api/v1/risk/status",
    "/api/v1/trading/equity?days=90",
    "/api/v1/trading/trades?status=open&limit=100",
    "/api/v1/notifications?limit=8",
    "/api/v1/trading/performance",
    "/api/v1/system/status",
]


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--url", default="http://127.0.0.1:8000")
    ap.add_argument("--user", default="viewer")
    ap.add_argument("--concurrency", type=int, default=8)
    ap.add_argument("--seconds", type=float, default=30)
    args = ap.parse_args()
    password = getpass.getpass(f"password for {args.user}: ")
    r = httpx.post(
        f"{args.url}/api/v1/auth/token", data={"username": args.user, "password": password}
    )
    r.raise_for_status()
    headers = {"Authorization": f"Bearer {r.json()['access_token']}"}

    lat: dict[str, list[float]] = defaultdict(list)
    errors: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    lock = threading.Lock()
    stop = time.perf_counter() + args.seconds

    def worker(offset: int) -> None:
        i = offset
        with httpx.Client(base_url=args.url, headers=headers, timeout=30) as c:
            while time.perf_counter() < stop:
                path = PATHS[i % len(PATHS)]
                i += 1
                t0 = time.perf_counter()
                try:
                    status = str(c.get(path).status_code)
                except httpx.HTTPError as exc:
                    status = type(exc).__name__
                dt = time.perf_counter() - t0
                with lock:
                    if status == "200":
                        lat[path].append(dt)
                    else:
                        errors[path][status] += 1

    threads = [threading.Thread(target=worker, args=(n,)) for n in range(args.concurrency)]
    started = time.perf_counter()
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    elapsed = time.perf_counter() - started

    def pct(xs: list[float], q: float) -> float:
        return statistics.quantiles(xs, n=100)[q - 1] * 1000 if len(xs) >= 2 else float("nan")

    total = sum(len(v) for v in lat.values())
    failed = sum(sum(e.values()) for e in errors.values())
    print(
        f"{total} ok, {failed} failed in {elapsed:.1f}s with {args.concurrency} clients: "
        f"{total / elapsed:.1f} req/s"
    )
    print(f"{'endpoint':48} {'n':>6} {'p50 ms':>8} {'p95 ms':>8} {'p99 ms':>8}  errors")
    for path in PATHS:
        xs = lat[path]
        print(
            f"{path:48} {len(xs):6d} {pct(xs, 50):8.1f} {pct(xs, 95):8.1f} {pct(xs, 99):8.1f}  "
            f"{dict(errors[path]) or ''}"
        )


if __name__ == "__main__":
    main()
