#!/usr/bin/env python3
"""Harvest all records from an InvenioRDM instance into JSONL.

InvenioRDM caps deep pagination (``default_max_results``, 10 000 by default), so
walking ``links.next`` until it runs out breaks as soon as the repository grows
past that limit -- the API answers HTTP 400 for the page beyond the cap.

This script therefore slices the query by the ``created`` date range: it probes
how many records a window holds and splits the window in half until every slice
fits under the limit.  A single day that is still too large is split into hours.
"""
import argparse
import gzip
import json
import os
import random
import sys
import time
from datetime import date, datetime, timedelta, timezone
from urllib.parse import urljoin

import requests

# Statuses that will not get better by retrying.
FATAL_STATUS = {400, 401, 403, 404, 410, 422}


class StopHarvest(Exception):
    """Raised when --max-pages is reached (smoke testing)."""


def open_maybe_gzip(path: str, mode: str):
    """Open ``path`` as text, transparently gzipping when it ends in .gz.

    A trailing ``.tmp`` (used for atomic writes) is ignored when deciding.
    """
    probe = path[:-4] if path.endswith(".tmp") else path
    if probe.endswith(".gz"):
        return gzip.open(path, mode, encoding="utf-8")
    return open(path, mode, encoding="utf-8")


def total_of(data: dict) -> int:
    """Read ``hits.total``, which is an int in InvenioRDM 8+ and a dict before."""
    total = (data.get("hits") or {}).get("total")
    if isinstance(total, dict):
        return int(total.get("value") or 0)
    return int(total or 0)


class Harvester:
    def __init__(self, args):
        self.args = args
        self.sess = requests.Session()
        self.sess.headers.update({"Accept": "application/json"})
        self.written = 0
        self.requests_made = 0
        self.pages = 0
        self.seen_ids: set[str] = set()

    # -- HTTP ------------------------------------------------------------
    def get(self, url: str, params: dict | None = None) -> dict:
        attempt = 0
        while True:
            attempt += 1
            try:
                r = self.sess.get(url, params=params, timeout=60)
            except requests.RequestException as exc:
                if attempt > self.args.max_retries:
                    raise SystemExit(f"[fatal] {exc} (after {attempt} attempts)")
                print(f"[retry {attempt}/{self.args.max_retries}] {exc}")
                time.sleep(min(60.0, 5.0 * attempt))
                continue

            if r.status_code == 429:
                retry_after = r.headers.get("Retry-After")
                sleep_s = float(retry_after) if retry_after else 10.0
                print(f"[429] rate-limited, sleeping {sleep_s:.1f}s")
                time.sleep(sleep_s)
                continue

            if r.status_code in FATAL_STATUS:
                raise SystemExit(
                    f"[fatal] HTTP {r.status_code} for {r.url}\n{r.text[:500]}"
                )

            if r.status_code >= 500:
                if attempt > self.args.max_retries:
                    raise SystemExit(f"[fatal] HTTP {r.status_code} for {r.url}")
                print(f"[retry {attempt}/{self.args.max_retries}] HTTP {r.status_code}")
                time.sleep(min(60.0, 5.0 * attempt))
                continue

            r.raise_for_status()
            self.requests_made += 1
            return r.json()

    # -- queries ---------------------------------------------------------
    def compose(self, window_q: str) -> str:
        if self.args.q:
            return f"({window_q}) AND ({self.args.q})"
        return window_q

    def probe_total(self, start: date, end: date) -> int:
        q = self.compose(f"created:[{start.isoformat()} TO {end.isoformat()}]")
        return total_of(self.get(self.args.base_url, params={"size": 1, "q": q}))

    # -- harvesting ------------------------------------------------------
    def harvest_window(self, start: date, end: date, out_f, total: int | None = None):
        if total is None:
            total = self.probe_total(start, end)
        if total == 0:
            return

        if total <= self.args.max_window:
            self.harvest_slice(start, end, out_f)
            return

        if start == end:
            print(f"[split] {start} holds {total} > {self.args.max_window}; "
                  f"splitting into hours")
            self.harvest_day_by_hours(start, out_f)
            return

        mid = start + (end - start) // 2
        left_total = self.probe_total(start, mid)
        print(f"[split] {start}..{end} holds {total} > {self.args.max_window} "
              f"-> {start}..{mid} ({left_total}) + "
              f"{mid + timedelta(days=1)}..{end} ({total - left_total})")
        self.harvest_window(start, mid, out_f, total=left_total)
        self.harvest_window(mid + timedelta(days=1), end, out_f,
                            total=total - left_total)

    def harvest_day_by_hours(self, day: date, out_f):
        for hour in range(24):
            start = f"{day.isoformat()}T{hour:02d}:00:00Z"
            end = (f"{day.isoformat()}T23:59:59Z" if hour == 23
                   else f"{day.isoformat()}T{hour + 1:02d}:00:00Z")
            q = self.compose(f"created:[{start} TO {end}]")
            total = total_of(self.get(self.args.base_url, params={"size": 1, "q": q}))
            if total == 0:
                continue
            if total > self.args.max_window:
                print(f"[warn] {start}..{end} holds {total} > "
                      f"{self.args.max_window}; truncating")
            self.harvest_slice_q(q, f"{start}..{end}", out_f)

    def harvest_slice(self, start: date, end: date, out_f):
        q = self.compose(f"created:[{start.isoformat()} TO {end.isoformat()}]")
        self.harvest_slice_q(q, f"{start.isoformat()}..{end.isoformat()}", out_f)

    def harvest_slice_q(self, q: str, label: str, out_f):
        params = {"size": self.args.size, "sort": self.args.sort, "q": q}
        if self.args.allversions:
            params["allversions"] = 1

        next_url = None
        slice_written = 0
        while True:
            if self.args.max_pages and self.pages >= self.args.max_pages:
                raise StopHarvest

            data = (self.get(next_url) if next_url
                    else self.get(self.args.base_url, params=params))
            self.pages += 1

            hits = ((data.get("hits") or {}).get("hits")) or []
            if not hits:
                break

            for rec in hits:
                rid = rec.get("id")
                if rid is not None:
                    if rid in self.seen_ids:
                        continue
                    self.seen_ids.add(rid)
                out_f.write(json.dumps(rec, ensure_ascii=False) + "\n")
                slice_written += 1
                self.written += 1
            out_f.flush()

            if slice_written >= self.args.max_window:
                print(f"[warn] slice {label} reached max-window "
                      f"({self.args.max_window}); stopping early")
                break

            nxt = (data.get("links") or {}).get("next")
            next_url = urljoin(self.args.base_url, nxt) if nxt else None
            if not next_url:
                break

            time.sleep(random.uniform(self.args.min_delay, self.args.max_delay))

        print(f"[slice] {label}: +{slice_written} (written={self.written})")


def parse_args():
    ap = argparse.ArgumentParser(
        description="Harvest all records from an InvenioRDM instance into JSONL, "
                    "slicing by `created` so the deep-pagination cap is never hit."
    )
    ap.add_argument("--base-url", default="https://nma.eosc.cz/api/records",
                    help="Base endpoint for searching records (default: NMA /api/records).")
    ap.add_argument("--out", default="nma_records.jsonl.gz",
                    help="Output file (recommended .jsonl.gz). Written atomically.")
    ap.add_argument("--size", type=int, default=100,
                    help="Page size (InvenioRDM default 10; 100 is usually accepted).")
    ap.add_argument("--sort", default="oldest",
                    help='Sort: "newest", "oldest", ... (see InvenioRDM sort options).')
    ap.add_argument("--q", default="",
                    help="Optional query-string filter, ANDed with the created window.")
    ap.add_argument("--allversions", action="store_true",
                    help="Include all versions (otherwise only latest).")
    ap.add_argument("--since", default="2000-01-01",
                    help="First day to harvest (YYYY-MM-DD, default 2000-01-01).")
    ap.add_argument("--until", default=None,
                    help="Last day to harvest (YYYY-MM-DD, default: today UTC).")
    ap.add_argument("--max-window", type=int, default=9000,
                    help="Max records per slice; must stay below the server's "
                         "deep-pagination cap (InvenioRDM default 10000).")
    ap.add_argument("--max-retries", type=int, default=5,
                    help="Retries for transient errors (5xx, timeouts).")
    ap.add_argument("--min-delay", type=float, default=0.2,
                    help="Minimum delay between requests (seconds).")
    ap.add_argument("--max-delay", type=float, default=0.8,
                    help="Maximum delay between requests (seconds).")
    ap.add_argument("--max-pages", type=int, default=0,
                    help="For testing: stop after N pages (0 = no limit).")
    return ap.parse_args()


def main():
    args = parse_args()

    since = date.fromisoformat(args.since)
    until = (date.fromisoformat(args.until) if args.until
             else datetime.now(timezone.utc).date())
    if since > until:
        raise SystemExit(f"[fatal] --since {since} is after --until {until}")

    harvester = Harvester(args)
    tmp_out = args.out + ".tmp"

    print(f"[start] {args.base_url} {since}..{until} "
          f"(max-window={args.max_window}, size={args.size})")

    try:
        with open_maybe_gzip(tmp_out, "wt") as out_f:
            harvester.harvest_window(since, until, out_f)
    except StopHarvest:
        print(f"[stop] max-pages reached: {args.max_pages}")
    except BaseException:
        # Keep the partial file for inspection, but never publish it as the result.
        print(f"[abort] partial output left in {tmp_out}", file=sys.stderr)
        raise

    os.replace(tmp_out, args.out)

    print(f"[ok] {harvester.written} records, {harvester.pages} pages, "
          f"{harvester.requests_made} requests")
    print(f"[ok] output: {args.out}")


if __name__ == "__main__":
    main()

