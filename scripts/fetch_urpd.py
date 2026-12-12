#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Daily incremental URPD snapshot collector (NewHedge standard non-entity-adjusted URPD).

Fetches the public NewHedge URPD snapshot endpoint (`cohort=all&weight=raw`),
validates structure and supply consistency strictly before touching disk, and
idempotently appends daily snapshots keyed by `date` to `data/urpd_daily.json`.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import random
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import requests

NEWHEDGE_URL = (
    "https://newhedge.io/api/v1/analytics/urpd_snapshot?cohort=all&weight=raw"
)

DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)

BUCKET_MIN = 900
BUCKET_MAX = 1300
SUPPLY_MIN = 19_500_000.0
SUPPLY_MAX = 21_000_000.0
SUM_REL_TOL = 1e-6
MIN_VALID_DATE = datetime(2020, 1, 1, tzinfo=timezone.utc).date()

EXIT_OK = 0
EXIT_FETCH_ERROR = 1
EXIT_VALIDATION_ERROR = 2

DEFAULT_OUTPUT_PATH = (
    Path(__file__).resolve().parent.parent / "data" / "urpd_daily.json"
)


class FetchError(Exception):
    """Raised when the upstream endpoint cannot be reached or fails HTTP/JSON parsing."""

    def __init__(self, message: str, *, status: int | None = None):
        super().__init__(message)
        self.status = status


class ValidationError(Exception):
    """Raised when payload validation or existing-store validation fails."""


def log(msg: str) -> None:
    """Emit a timestamped UTC log line."""
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    print(f"[{ts}] {msg}")


def is_finite_number(val: Any) -> bool:
    """Return True if val is an int or float (not bool) and finite."""
    return (
        isinstance(val, (int, float))
        and not isinstance(val, bool)
        and math.isfinite(float(val))
    )


def fetch_json(
    url: str, *, timeout: float, retries: int, ua: str
) -> tuple[Any, dict[str, Any]]:
    """Fetch JSON with exponential backoff; do not retry HTTP 429 rate limits."""
    headers = {
        "User-Agent": ua,
        "Accept": "application/json",
        "Accept-Language": "en-US,en;q=0.9",
    }
    last_err: FetchError | None = None
    started = time.monotonic()

    for attempt in range(1, max(1, retries) + 1):
        try:
            resp = requests.get(url, headers=headers, timeout=timeout)
            status = resp.status_code
            if status == 429:
                raise FetchError(
                    "HTTP 429 rate limited; aborting without retry", status=429
                )
            if status >= 400:
                last_err = FetchError(f"HTTP {status}", status=status)
            else:
                elapsed_ms = int((time.monotonic() - started) * 1000)
                try:
                    payload = resp.json()
                except ValueError as exc:
                    raise FetchError(
                        f"Response is not valid JSON ({len(resp.content)} bytes)",
                        status=status,
                    ) from exc
                return payload, {
                    "http_status": status,
                    "elapsed_ms": elapsed_ms,
                    "attempts": attempt,
                }
        except FetchError:
            raise
        except requests.exceptions.Timeout:
            last_err = FetchError("Network timeout")
        except requests.exceptions.RequestException as exc:
            last_err = FetchError(f"Request failed: {exc}")

        log(f"WARN attempt {attempt}/{retries} failed: {last_err}")
        if attempt < retries:
            delay = min(2 ** (attempt - 1), 8) + random.uniform(0, 0.5)
            log(f"INFO backing off {delay:.2f}s before retry...")
            time.sleep(delay)

    raise last_err or FetchError("Unknown fetch failure")


def validate_snapshot(payload: Any) -> dict[str, Any]:
    """
    Validate a NewHedge URPD snapshot payload before persistence.

    Returns normalized snapshot dict ready to be stored under `snapshots[date]`.
    Raises ValidationError with all failures if any check fails.
    """
    errors: list[str] = []

    if not isinstance(payload, dict):
        raise ValidationError(
            f"Payload must be JSON object, got {type(payload).__name__}"
        )

    weight = payload.get("weight")
    if weight != "raw":
        errors.append(f"Expected weight=='raw', got {weight!r}")

    cohort = payload.get("cohort")
    if cohort != "all":
        errors.append(f"Expected cohort=='all', got {cohort!r}")

    snap_date = payload.get("date")
    if not isinstance(snap_date, str) or len(snap_date) != 10:
        errors.append(f"Invalid date format (expected YYYY-MM-DD): {snap_date!r}")
    else:
        try:
            parsed_date = datetime.strptime(snap_date, "%Y-%m-%d").date()
            max_allowed = (datetime.now(timezone.utc) + timedelta(days=2)).date()
            if parsed_date < MIN_VALID_DATE or parsed_date > max_allowed:
                errors.append(
                    f"Date {snap_date} outside valid range "
                    f"[{MIN_VALID_DATE.isoformat()}, {max_allowed.isoformat()}]"
                )
        except ValueError:
            errors.append(f"Invalid calendar date: {snap_date!r}")

    close = payload.get("close")
    if close is not None:
        if not is_finite_number(close) or float(close) <= 0:
            errors.append(f"close must be finite number > 0 or null, got {close!r}")

    buckets = payload.get("buckets")
    normalized_buckets: list[list[float | None]] = []
    supplies: list[float] = []
    floors: list[float] = []

    if not isinstance(buckets, list):
        errors.append(f"buckets must be list, got {type(buckets).__name__}")
    else:
        n_buckets = len(buckets)
        if not (BUCKET_MIN <= n_buckets <= BUCKET_MAX):
            errors.append(
                f"Bucket count {n_buckets} outside expected [{BUCKET_MIN}, {BUCKET_MAX}]"
            )

        bad_bucket_msgs: list[str] = []
        for idx, b in enumerate(buckets):
            if not isinstance(b, dict):
                bad_bucket_msgs.append(f"idx={idx}: not object")
                continue
            pf = b.get("price_floor")
            sup = b.get("supply")
            rc = b.get("realized_cap")
            upnl = b.get("unrealized_pnl")

            if not is_finite_number(pf) or float(pf) < 0:
                bad_bucket_msgs.append(f"idx={idx}: invalid price_floor={pf!r}")
                continue
            if not is_finite_number(sup) or float(sup) < 0:
                bad_bucket_msgs.append(f"idx={idx}: invalid supply={sup!r}")
                continue
            if rc is not None and not is_finite_number(rc):
                bad_bucket_msgs.append(f"idx={idx}: invalid realized_cap={rc!r}")
                continue
            if upnl is not None and not is_finite_number(upnl):
                bad_bucket_msgs.append(f"idx={idx}: invalid unrealized_pnl={upnl!r}")
                continue

            pf_f = float(pf)
            sup_f = float(sup)
            rc_f = float(rc) if rc is not None else None
            upnl_f = float(upnl) if upnl is not None else None

            floors.append(pf_f)
            supplies.append(sup_f)
            normalized_buckets.append([pf_f, sup_f, rc_f, upnl_f])

        if bad_bucket_msgs:
            errors.append(
                f"Invalid bucket entries ({len(bad_bucket_msgs)}): "
                + "; ".join(bad_bucket_msgs[:5])
            )

        if len(floors) >= 2:
            if not all(floors[i] <= floors[i + 1] for i in range(len(floors) - 1)):
                errors.append("price_floor is not monotonically non-decreasing")

    total_supply = payload.get("total_supply")
    if not is_finite_number(total_supply):
        errors.append(f"total_supply must be finite number, got {total_supply!r}")
        total_f = None
    else:
        total_f = float(total_supply)
        if not (SUPPLY_MIN <= total_f <= SUPPLY_MAX):
            errors.append(
                f"total_supply {total_f:,.2f} outside range "
                f"[{SUPPLY_MIN:,.0f}, {SUPPLY_MAX:,.0f}]"
            )

    sum_supply = sum(supplies)
    sum_rel_error = None
    if total_f and total_f > 0 and supplies:
        sum_rel_error = abs(sum_supply - total_f) / total_f
        if sum_rel_error > SUM_REL_TOL:
            errors.append(
                f"Sum supply mismatch: sum={sum_supply:.6f}, "
                f"total_supply={total_f:.6f}, rel_err={sum_rel_error:.3e} > {SUM_REL_TOL:.1e}"
            )
    elif not supplies and isinstance(buckets, list):
        errors.append("No valid buckets available to verify supply sum")

    if errors:
        raise ValidationError(" | ".join(errors))

    fetched_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return {
        "date": snap_date,
        "close": float(close) if close is not None else None,
        "cohort": cohort,
        "weight": weight,
        "aggregation": payload.get("aggregation"),
        "total_supply": total_f,
        "sum_supply": sum_supply,
        "sum_rel_error": sum_rel_error,
        "bucket_count": len(normalized_buckets),
        "fetched_at": fetched_at,
        "buckets": normalized_buckets,
    }


def load_existing_store(path: Path) -> dict[str, Any]:
    """Load and structurally validate an existing daily URPD JSON store."""
    if not path.exists():
        return {"snapshots": {}}

    try:
        raw_text = path.read_text(encoding="utf-8")
        data = json.loads(raw_text)
    except Exception as exc:
        raise ValidationError(
            f"Existing store {path} cannot be parsed cleanly: {exc}"
        ) from exc

    if not isinstance(data, dict) or not isinstance(data.get("snapshots"), dict):
        raise ValidationError(
            f"Existing store {path} has invalid structure (missing snapshots dict)"
        )
    return data


def build_store_payload(snapshots: dict[str, Any], latest_entry: dict[str, Any]) -> dict[str, Any]:
    """Assemble sorted output store JSON structure."""
    sorted_dates = sorted(snapshots.keys())
    ordered_snapshots = {d: snapshots[d] for d in sorted_dates}
    latest_date = sorted_dates[-1]
    latest_snap = ordered_snapshots[latest_date]
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    return {
        "metadata": {
            "schema_version": 1,
            "source": "newhedge",
            "endpoint": NEWHEDGE_URL,
            "methodology": "standard_urpd_raw_non_entity_adjusted",
            "cohort": latest_entry.get("cohort", "all"),
            "weight": latest_entry.get("weight", "raw"),
            "aggregation": latest_entry.get("aggregation", "log200"),
            "updated_at": now_iso,
            "snapshot_count": len(sorted_dates),
            "date_range": {
                "start": sorted_dates[0],
                "end": sorted_dates[-1],
            },
            "bucket_fields": [
                "price_floor",
                "supply",
                "realized_cap",
                "unrealized_pnl",
            ],
        },
        "latest": {
            "date": latest_snap["date"],
            "close": latest_snap.get("close"),
            "total_supply": latest_snap["total_supply"],
            "sum_supply": latest_snap["sum_supply"],
            "bucket_count": latest_snap["bucket_count"],
        },
        "snapshots": ordered_snapshots,
    }


def write_json_atomic(path: Path, payload: dict[str, Any]) -> int:
    """Write compact JSON atomically via temp file and return byte size."""
    path.parent.mkdir(parents=True, exist_ok=True)
    raw_bytes = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode(
        "utf-8"
    )
    tmp_path = path.with_name(f".{path.name}.tmp")
    tmp_path.write_bytes(raw_bytes)
    os.replace(tmp_path, path)
    return len(raw_bytes)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="Fetch and idempotently store daily NewHedge URPD snapshot."
    )
    ap.add_argument(
        "--output",
        type=Path,
        default=DEFAULT_OUTPUT_PATH,
        help="Target daily snapshot JSON file (default: data/urpd_daily.json)",
    )
    ap.add_argument(
        "--timeout",
        type=float,
        default=45.0,
        help="HTTP timeout seconds per attempt (default: 45)",
    )
    ap.add_argument(
        "--retries",
        type=int,
        default=3,
        help="Max attempts for transient network errors (default: 3)",
    )
    ap.add_argument(
        "--force-overwrite-date",
        action="store_true",
        help="Overwrite existing snapshot if the returned date already exists",
    )
    args = ap.parse_args(argv)

    log(f"INFO fetching {NEWHEDGE_URL}")
    try:
        payload, meta = fetch_json(
            NEWHEDGE_URL,
            timeout=args.timeout,
            retries=args.retries,
            ua=DEFAULT_UA,
        )
    except FetchError as exc:
        log(f"ERROR fetch failed (preserving existing data): {exc}")
        return EXIT_FETCH_ERROR

    log(
        f"INFO fetched HTTP {meta['http_status']} in {meta['elapsed_ms']} ms "
        f"(attempt {meta['attempts']})"
    )

    try:
        snapshot = validate_snapshot(payload)
    except ValidationError as exc:
        log(f"ERROR validation failed (preserving existing data): {exc}")
        return EXIT_VALIDATION_ERROR

    log(
        f"INFO validation PASS: date={snapshot['date']}, "
        f"weight={snapshot['weight']}, cohort={snapshot['cohort']}, "
        f"buckets={snapshot['bucket_count']}, "
        f"total_supply={snapshot['total_supply']:,.2f}, "
        f"sum_supply={snapshot['sum_supply']:,.2f}, "
        f"sum_rel_error={snapshot['sum_rel_error']:.3e}"
    )

    try:
        store = load_existing_store(args.output)
    except ValidationError as exc:
        log(f"ERROR existing store check failed (preserving file): {exc}")
        return EXIT_VALIDATION_ERROR

    snapshots = store["snapshots"]
    snap_date = snapshot["date"]

    if snap_date in snapshots and not args.force_overwrite_date:
        log(
            f"INFO snapshot for date={snap_date} already exists in {args.output}; "
            "skipping write (idempotent no-op)"
        )
        return EXIT_OK

    snapshots[snap_date] = snapshot
    out_payload = build_store_payload(snapshots, snapshot)
    written_bytes = write_json_atomic(args.output, out_payload)
    log(
        f"INFO saved snapshot date={snap_date} to {args.output} "
        f"(total snapshots={len(snapshots)}, size={written_bytes:,} bytes)"
    )
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
