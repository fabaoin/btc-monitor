"""Independent Blockmetric multi-exchange BTC order book heatmap collector.

Fetches 30-day (hours=720) order book heatmap snapshots from:
  GET https://api.blockmetric.io/v1/orderbook/BTC

Reads API key strictly from environment variable BLOCKMETRIC_API_KEY.
Never logs, prints, or stores the API key in output files.
Preserves prior valid heatmap data on any failure.
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import statistics
import sys
import time
from typing import Any, Callable

import requests

ROOT_DIR = Path(__file__).resolve().parent.parent
OUTPUT_PATH = ROOT_DIR / "data" / "orderbook_heatmap.json"
API_URL = "https://api.blockmetric.io/v1/orderbook/BTC"
DEFAULT_HOURS = int(os.getenv("BLOCKMETRIC_HOURS", "720"))
REQUEST_TIMEOUT_SEC = float(os.getenv("BLOCKMETRIC_TIMEOUT_SEC", "45"))
MAX_RETRIES = int(os.getenv("BLOCKMETRIC_MAX_RETRIES", "5"))
PER_VENUE_MAX_RETRIES = 2
PER_VENUE_SLEEP_SEC = 1.5
CORE_VENUES = ("hyperliquid", "binance", "bybit", "gate", "lighter")

UNIT_KEYS = ("unit", "units", "currency", "quote", "denomination", "meta")


def utc_now_iso() -> str:
    """Return current UTC ISO-8601 timestamp."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso_seconds(ts: str) -> float | None:
    """Parse ISO-8601 timestamp string to epoch seconds."""
    try:
        return datetime.fromisoformat(str(ts).replace("Z", "+00:00")).timestamp()
    except Exception:
        return None


def sanitize_error_text(msg: str, api_key: str | None = None) -> str:
    """Strip any accidental secret fragments from error text."""
    clean = str(msg)
    if api_key:
        clean = clean.replace(api_key, "[REDACTED]")
    return clean[:500]


def classify_error_type(err_msg: str) -> str:
    """Classify failure into deterministic category for metadata diagnostics."""
    if "BLOCKMETRIC_API_KEY is missing or empty" in err_msg:
        return "missing_secret"
    if "HTTP 401" in err_msg:
        return "http_401"
    if "HTTP 403" in err_msg:
        return "http_403"
    if "HTTP 429" in err_msg:
        return "http_429"
    if "HTTP 503" in err_msg:
        return "http_503"
    lower = err_msg.lower()
    if any(k in lower for k in ("timeout", "ssl", "connection", "request", "http ")):
        return "request_error"
    return "validation_error"


def percentile(sorted_vals: list[float], pct: float) -> float | None:
    """Compute linear-interpolated percentile from a pre-sorted list."""
    if not sorted_vals:
        return None
    if len(sorted_vals) == 1:
        return sorted_vals[0]
    idx = (len(sorted_vals) - 1) * (pct / 100.0)
    lo = int(math.floor(idx))
    hi = int(math.ceil(idx))
    if lo == hi:
        return sorted_vals[lo]
    frac = idx - lo
    return sorted_vals[lo] * (1.0 - frac) + sorted_vals[hi] * frac


def sanitize_matrix(
    raw_matrix: Any,
    name: str,
) -> tuple[list[list[int | float | None]], int, list[float], int]:
    """Validate 2D matrix shape and convert cells to finite numbers or None."""
    if not isinstance(raw_matrix, list) or not raw_matrix:
        raise ValueError(f"{name} matrix is empty or not a list")

    first_len = len(raw_matrix[0]) if isinstance(raw_matrix[0], list) else -1
    if first_len <= 0:
        raise ValueError(f"{name} first row is empty or invalid")

    cleaned: list[list[int | float | None]] = []
    nonzero_vals: list[float] = []
    null_or_invalid = 0

    for row_idx, row in enumerate(raw_matrix):
        if not isinstance(row, list):
            raise ValueError(f"{name} row {row_idx} is not a list")
        if len(row) != first_len:
            raise ValueError(
                f"{name} inconsistent row length at row {row_idx}: {len(row)} != {first_len}"
            )
        clean_row: list[int | float | None] = []
        for cell in row:
            if cell is None or isinstance(cell, bool):
                clean_row.append(None)
                null_or_invalid += 1
                continue
            try:
                val = float(cell)
            except (TypeError, ValueError):
                clean_row.append(None)
                null_or_invalid += 1
                continue
            if not math.isfinite(val):
                clean_row.append(None)
                null_or_invalid += 1
                continue
            val = round(val, 6)
            out_val: int | float = int(val) if val.is_integer() else val
            clean_row.append(out_val)
            if val != 0.0:
                nonzero_vals.append(val)
        cleaned.append(clean_row)

    return cleaned, first_len, nonzero_vals, null_or_invalid


def detect_unit_info(
    payload: dict[str, Any],
    data_obj: dict[str, Any],
    hm_obj: dict[str, Any],
) -> tuple[bool, str, dict[str, Any]]:
    """Inspect API response for explicit unit/currency metadata."""
    found: dict[str, Any] = {}
    for scope_name, scope in (("top", payload), ("data", data_obj), ("heatmap", hm_obj)):
        for k in UNIT_KEYS:
            if k in scope and scope[k] is not None:
                found[f"{scope_name}.{k}"] = scope[k]

    max_usd = hm_obj.get("maxUsd")
    if isinstance(max_usd, (int, float)) and not isinstance(max_usd, bool) and math.isfinite(float(max_usd)) and float(max_usd) > 0:
        found["heatmap.maxUsd"] = max_usd
        return True, "USD", found

    depth_obj = data_obj.get("depth")
    if isinstance(depth_obj, list) and any(
        isinstance(item, dict) and ("bidUsd" in item or "askUsd" in item)
        for item in depth_obj
    ):
        found["data.depth_usd_fields"] = True
        return True, "USD", found

    for val in found.values():
        if isinstance(val, str) and val.strip():
            return True, val.strip(), found
        if isinstance(val, dict):
            for subk in ("unit", "units", "currency", "quote"):
                subv = val.get(subk)
                if isinstance(subv, str) and subv.strip():
                    return True, subv.strip(), found

    return False, "API 原始聚合值（单位待确认）", found


def _clean_num(val: Any, digits: int = 4) -> int | float | None:
    """Convert numeric value to rounded int/float, or None if invalid/non-finite."""
    if val is None or isinstance(val, bool):
        return None
    try:
        f = float(val)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(f):
        return None
    f = round(f, digits)
    return int(f) if f.is_integer() else f


def sanitize_candles(raw_candles: Any, expected_len: int) -> dict[str, list[int | float | None]] | None:
    """Extract and sanitize OHLC candles aligned to heatmap.times length."""
    if not isinstance(raw_candles, dict) or expected_len <= 0:
        return None
    out: dict[str, list[int | float | None]] = {}
    for k in ("o", "h", "l", "c"):
        arr = raw_candles.get(k)
        if not isinstance(arr, list) or len(arr) != expected_len:
            return None
        out[k] = [_clean_num(v, 4) for v in arr]
    return out


def sanitize_depth(raw_depth: Any, limit: int = 10) -> list[dict[str, Any]]:
    """Extract compact orderbook depth band summary entries."""
    if not isinstance(raw_depth, list):
        return []
    out: list[dict[str, Any]] = []
    for item in raw_depth[:limit]:
        if not isinstance(item, dict):
            continue
        out.append({
            "pct": _clean_num(item.get("pct"), 6),
            "band": _clean_num(item.get("band"), 6),
            "bidUsd": _clean_num(item.get("bidUsd"), 2),
            "askUsd": _clean_num(item.get("askUsd"), 2),
            "imbalance": _clean_num(item.get("imbalance"), 6),
        })
    return out


def sanitize_walls(raw_walls: Any, limit: int = 60) -> list[dict[str, Any]]:
    """Extract and prioritize active/largest order book walls cleanly."""
    if not isinstance(raw_walls, list):
        return []
    cleaned: list[dict[str, Any]] = []
    for item in raw_walls:
        if not isinstance(item, dict):
            continue
        usd = _clean_num(item.get("usd"), 2)
        px = _clean_num(item.get("px"), 2)
        if usd is None or px is None:
            continue
        cleaned.append({
            "id": item.get("id"),
            "venue": str(item.get("venue") or ""),
            "side": str(item.get("side") or "").lower(),
            "px": px,
            "top": _clean_num(item.get("top"), 2),
            "usd": usd,
            "maxUsd": _clean_num(item.get("maxUsd"), 2),
            "firstUsd": _clean_num(item.get("firstUsd"), 2),
            "firstSeen": item.get("firstSeen"),
            "lastSeen": item.get("lastSeen"),
            "endedAt": item.get("endedAt"),
        })
    # Prioritize active walls (endedAt is None) first, then largest USD size
    cleaned.sort(
        key=lambda w: (
            1 if w["endedAt"] is None else 0,
            float(w["usd"] or 0),
        ),
        reverse=True,
    )
    return cleaned[:limit]


def parse_and_validate_heatmap(payload: Any) -> dict[str, Any]:
    """Validate Blockmetric /v1/orderbook/BTC response and compute matrix diagnostics."""
    if not isinstance(payload, dict):
        raise ValueError("API response root is not a JSON object")

    data_obj = payload.get("data")
    if not isinstance(data_obj, dict):
        raise ValueError("Missing 'data' object in API response")

    hm = data_obj.get("heatmap")
    if not isinstance(hm, dict):
        raise ValueError("Missing 'data.heatmap' object in API response")

    times = hm.get("times")
    prices = hm.get("prices")
    raw_bid = hm.get("bid")
    raw_ask = hm.get("ask")

    if not isinstance(times, list) or not times:
        raise ValueError("heatmap.times is empty or missing")
    if not isinstance(prices, list) or not prices:
        raise ValueError("heatmap.prices is empty or missing")

    clean_prices: list[float] = []
    for p in prices:
        pf = float(p)
        if not math.isfinite(pf):
            raise ValueError(f"Non-finite price value: {p}")
        clean_prices.append(pf)

    clean_times = [str(t) for t in times]

    bid_clean, bid_col_len, bid_nz, bid_nulls = sanitize_matrix(raw_bid, "bid")
    ask_clean, ask_col_len, ask_nz, ask_nulls = sanitize_matrix(raw_ask, "ask")

    bid_len = len(bid_clean)
    ask_len = len(ask_clean)
    if bid_len != ask_len or bid_col_len != ask_col_len:
        raise ValueError(
            f"bid/ask shape mismatch: bid=({bid_len}, {bid_col_len}) vs ask=({ask_len}, {ask_col_len})"
        )

    t_len = len(clean_times)
    p_len = len(clean_prices)

    if bid_len == t_len and bid_col_len == p_len:
        matrix_order = "time_price"
    elif bid_len == p_len and bid_col_len == t_len:
        matrix_order = "price_time"
    else:
        raise ValueError(
            f"Matrix dimensions ({bid_len}x{bid_col_len}) do not match "
            f"times({t_len}) and prices({p_len})"
        )

    # Time step & price step diagnostics
    ts_secs = [s for s in (parse_iso_seconds(t) for t in clean_times) if s is not None]
    time_diffs_h = [
        round((ts_secs[i] - ts_secs[i - 1]) / 3600.0, 4)
        for i in range(1, len(ts_secs))
        if ts_secs[i] > ts_secs[i - 1]
    ]
    price_diffs = [
        round(abs(clean_prices[i] - clean_prices[i - 1]), 6)
        for i in range(1, len(clean_prices))
        if clean_prices[i] != clean_prices[i - 1]
    ]

    bid_sorted = sorted(bid_nz)
    ask_sorted = sorted(ask_nz)

    unit_confirmed, unit_label, unit_fields = detect_unit_info(payload, data_obj, hm)
    venues_raw = hm.get("venues")
    venues_list = [str(v) for v in venues_raw] if isinstance(venues_raw, list) else []

    raw_mid = hm.get("mid")
    clean_mid: list[int | float | None] | None = None
    if isinstance(raw_mid, list) and len(raw_mid) == t_len:
        clean_mid = [_clean_num(mv, 4) for mv in raw_mid]

    clean_candles = sanitize_candles(hm.get("candles"), t_len)
    clean_depth = sanitize_depth(data_obj.get("depth"), limit=10)
    # Current book buckets per venue (coarse layers reach ~±25% of mid,
    # far below the heatmap grid floor after a crash).
    current_book = []
    for v in data_obj.get("venues") or []:
        if not isinstance(v, dict):
            continue
        for side in ("bids", "asks"):
            for b in v.get(side) or []:
                if isinstance(b, dict) and isinstance(b.get("px"), (int, float)) and isinstance(b.get("usd"), (int, float)):
                    current_book.append({"side": side, "px": float(b["px"]), "usd": float(b["usd"])})
    clean_walls = sanitize_walls(data_obj.get("walls"), limit=60)

    col_ms = hm.get("colMs") if isinstance(hm.get("colMs"), (int, float)) and not isinstance(hm.get("colMs"), bool) else None
    row_step = hm.get("rowStep") if isinstance(hm.get("rowStep"), (int, float)) and not isinstance(hm.get("rowStep"), bool) else None
    max_usd = hm.get("maxUsd") if isinstance(hm.get("maxUsd"), (int, float)) and not isinstance(hm.get("maxUsd"), bool) else None
    meta_obj = payload.get("meta") if isinstance(payload.get("meta"), dict) else {}
    source_updated_at = hm.get("updatedAt") or data_obj.get("updatedAt") or meta_obj.get("updatedAt")
    license_obj = meta_obj.get("license") if isinstance(meta_obj.get("license"), dict) else {}
    attribution_obj = meta_obj.get("attribution") if isinstance(meta_obj.get("attribution"), dict) else {}
    attribution = attribution_obj.get("text") or license_obj.get("attribution")
    plan = meta_obj.get("plan")

    diagnostics = {
        "times_length": t_len,
        "prices_length": p_len,
        "bid_length": bid_len,
        "ask_length": ask_len,
        "bid_first_row_length": len(bid_clean[0]),
        "bid_last_row_length": len(bid_clean[-1]),
        "ask_first_row_length": len(ask_clean[0]),
        "ask_last_row_length": len(ask_clean[-1]),
        "matrix_order": matrix_order,
        "bid_nonzero_count": len(bid_nz),
        "bid_min_nonzero": bid_sorted[0] if bid_sorted else None,
        "bid_max": bid_sorted[-1] if bid_sorted else None,
        "bid_p95": round(percentile(bid_sorted, 95), 4) if bid_sorted else None,
        "bid_p99": round(percentile(bid_sorted, 99), 4) if bid_sorted else None,
        "bid_sum": round(sum(bid_nz), 4),
        "bid_sample_nonzero": bid_nz[:8],
        "ask_nonzero_count": len(ask_nz),
        "ask_min_nonzero": ask_sorted[0] if ask_sorted else None,
        "ask_max": ask_sorted[-1] if ask_sorted else None,
        "ask_p95": round(percentile(ask_sorted, 95), 4) if ask_sorted else None,
        "ask_p99": round(percentile(ask_sorted, 99), 4) if ask_sorted else None,
        "ask_sum": round(sum(ask_nz), 4),
        "ask_sample_nonzero": ask_nz[:8],
        "null_or_invalid_cells": bid_nulls + ask_nulls,
        "time_range": [clean_times[0], clean_times[-1]],
        "median_time_step_hours": statistics.median(time_diffs_h) if time_diffs_h else None,
        "price_range": [min(clean_prices), max(clean_prices)],
        "median_price_step": statistics.median(price_diffs) if price_diffs else None,
        "raw_top_keys": sorted(payload.keys()),
        "raw_data_keys": sorted(data_obj.keys()),
        "raw_heatmap_keys": sorted(hm.keys()),
        "venues_returned": venues_list,
        "unit_fields_found": unit_fields,
    }

    return {
        "coin": str(hm.get("coin") or "BTC"),
        "venues": venues_list,
        "times": clean_times,
        "prices": clean_prices,
        "bid": bid_clean,
        "ask": ask_clean,
        "mid": clean_mid,
        "candles": clean_candles,
        "depth": clean_depth,
        "walls": clean_walls,
        "current_book": current_book,
        "col_ms": col_ms,
        "row_step": row_step,
        "max_usd": max_usd,
        "source_updated_at": str(source_updated_at) if source_updated_at else None,
        "attribution": str(attribution) if attribution else None,
        "plan": str(plan) if plan else None,
        "matrix_order": matrix_order,
        "unit_confirmed": unit_confirmed,
        "unit_label": unit_label,
        "diagnostics": diagnostics,
    }


def fetch_blockmetric_json(
    session: requests.Session,
    api_key: str,
    *,
    hours: int = DEFAULT_HOURS,
    venue: str | None = None,
    max_retries: int = MAX_RETRIES,
) -> tuple[dict[str, Any], str]:
    """Fetch orderbook heatmap JSON from Blockmetric with auth fallback & backoff."""
    params: dict[str, Any] = {"hours": hours}
    if venue:
        params["venue"] = venue

    auth_modes = [
        ("Authorization: Bearer", {"Authorization": f"Bearer {api_key}", "Accept": "application/json"}),
        ("x-api-key", {"x-api-key": api_key, "Accept": "application/json"}),
    ]

    auth_idx = 0
    last_error: Exception | None = None

    for attempt in range(max_retries):
        auth_name, headers = auth_modes[auth_idx]
        try:
            resp = session.get(API_URL, params=params, headers=headers, timeout=REQUEST_TIMEOUT_SEC)
            if resp.status_code == 401:
                body_preview = sanitize_error_text(resp.text, api_key)
                resp.close()
                if auth_idx == 0:
                    print(
                        f"[Orderbook-Heatmap] HTTP 401 Unauthorized using {auth_name}; trying fallback header x-api-key",
                        flush=True,
                    )
                    auth_idx = 1
                    continue
                print(f"[Orderbook-Heatmap] HTTP 401 Unauthorized using {auth_name}", flush=True)
                raise RuntimeError(f"HTTP 401 Unauthorized ({auth_name}): {body_preview}")
            if resp.status_code == 403:
                body_preview = sanitize_error_text(resp.text, api_key)
                resp.close()
                print(f"[Orderbook-Heatmap] HTTP 403 Forbidden using {auth_name}", flush=True)
                raise RuntimeError(f"HTTP 403 Forbidden ({auth_name}): {body_preview}")
            if resp.status_code in (429, 503) or 500 <= resp.status_code < 600:
                retry_after = resp.headers.get("Retry-After")
                if retry_after and retry_after.isdigit():
                    delay = min(max(float(retry_after), 3.0), 60.0)
                else:
                    delay = min(3.0 * (2**attempt), 45.0)
                body_preview = sanitize_error_text(resp.text, api_key)
                status_code = resp.status_code
                resp.close()
                if status_code == 429:
                    status_label = "HTTP 429 Too Many Requests"
                elif status_code == 503:
                    status_label = "HTTP 503 Service Busy"
                else:
                    status_label = f"HTTP {status_code} Server Error"
                print(
                    f"[Orderbook-Heatmap] {status_label} (attempt {attempt + 1}/{max_retries}, delay={delay:.1f}s)",
                    flush=True,
                )
                if attempt < max_retries - 1:
                    time.sleep(delay)
                    continue
                raise RuntimeError(f"{status_label}: {body_preview}")
            resp.raise_for_status()
            if not resp.text or not resp.text.strip():
                raise ValueError("Empty response body from Blockmetric API")
            payload = resp.json()
            return payload, auth_name
        except requests.RequestException as exc:
            last_error = exc
            print(
                f"[Orderbook-Heatmap] Request exception (attempt {attempt + 1}/{max_retries}): "
                f"{sanitize_error_text(str(exc), api_key)}",
                flush=True,
            )
            if attempt < max_retries - 1:
                time.sleep(min(2.5 * (2**attempt), 30.0))
                continue
            raise RuntimeError(sanitize_error_text(str(exc), api_key)) from exc

    raise RuntimeError(sanitize_error_text(str(last_error or "Unknown Blockmetric error"), api_key))


def load_existing_heatmap(path: Path) -> dict[str, Any]:
    """Load existing orderbook_heatmap.json if present and valid."""
    if not path.exists():
        return {}
    try:
        with path.open("r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_json_atomic(path: Path, data: dict[str, Any]) -> int:
    """Atomically write compact JSON (strictly forbidding NaN/Infinity)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(".json.tmp")
    with tmp_path.open("w", encoding="utf-8", newline="\n") as fh:
        json.dump(data, fh, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
        fh.write("\n")
    os.replace(tmp_path, path)
    return path.stat().st_size


def merge_price_range(primary: dict[str, Any], secondary: dict[str, Any]) -> dict[str, Any]:
    """Union the price grids of two heatmap windows (e.g. 720h + 168h).

    The API anchors each window's price grid to that window's price range, so a
    30d window after a crash starts near the crash low and hides bids below it.
    A shorter recent window has a lower grid; merging extends coverage downward
    (and upward after a rally). Cells a window does not cover stay null.
    Only time_price matrix order is merged; anything else returns primary.
    """
    if primary.get("matrix_order") != "time_price" or secondary.get("matrix_order") != "time_price":
        return primary
    prices = sorted(set(primary["prices"]) | set(secondary["prices"]))
    if prices == sorted(primary["prices"]):
        return primary
    p_idx = {p: i for i, p in enumerate(prices)}
    sec_time_idx = {t: i for i, t in enumerate(secondary["times"])}
    step = primary.get("row_step") or 500

    def remap(mat_p, mat_s):
        out = []
        for ti, t in enumerate(primary["times"]):
            row = [None] * len(prices)
            for pj, p in enumerate(primary["prices"]):
                row[p_idx[p]] = mat_p[ti][pj]
            si = sec_time_idx.get(t)
            if si is not None:
                for pj, p in enumerate(secondary["prices"]):
                    # nearest union row within half a primary step
                    cand = min(prices, key=lambda q: abs(q - p))
                    if abs(cand - p) <= step / 2 and row[p_idx[cand]] is None:
                        row[p_idx[cand]] = mat_s[si][pj]
            out.append(row)
        return out

    merged = dict(primary)
    merged["prices"] = prices
    merged["bid"] = remap(primary["bid"], secondary["bid"])
    merged["ask"] = remap(primary["ask"], secondary["ask"])
    diag = dict(primary.get("diagnostics") or {})
    diag["merged_price_range"] = [prices[0], prices[-1]]
    diag["merged_from_windows"] = "720h+168h"
    merged["diagnostics"] = diag
    return merged


def merge_current_book(parsed: dict[str, Any]) -> dict[str, Any]:
    """Extend the price grid with current-book buckets, latest column only.

    Heatmap grids stop near the window low; current coarse buckets reach
    ~25% below mid. Aggregated onto the primary $500 grid; historical
    columns stay null below the original floor (no fabricated history).
    """
    book = parsed.get("current_book") or []
    if not book or parsed.get("matrix_order") != "time_price" or not parsed.get("times"):
        return parsed
    step = parsed.get("row_step") or 500
    agg = {"bids": {}, "asks": {}}
    for b in book:
        row = int(b["px"] // step) * step
        agg[b["side"]][row] = agg[b["side"]].get(row, 0.0) + b["usd"]
    extra = sorted(set(agg["bids"]) | set(agg["asks"]))
    prices = sorted(set(parsed["prices"]) | set(extra))
    if prices == sorted(parsed["prices"]):
        return parsed
    p_idx = {p: i for i, p in enumerate(prices)}
    last = len(parsed["times"]) - 1

    def remap(mat, side):
        out = []
        for ti in range(len(parsed["times"])):
            row = [None] * len(prices)
            for pj, p in enumerate(parsed["prices"]):
                row[p_idx[p]] = mat[ti][pj]
            if ti == last:
                for rp, usd in agg[side].items():
                    if row[p_idx[rp]] is None:
                        row[p_idx[rp]] = round(usd)
            out.append(row)
        return out

    merged = dict(parsed)
    merged["prices"] = prices
    merged["bid"] = remap(parsed["bid"], "bids")
    merged["ask"] = remap(parsed["ask"], "asks")
    diag = dict(parsed.get("diagnostics") or {})
    diag["current_book_extended_range"] = [prices[0], prices[-1]]
    merged["diagnostics"] = diag
    return merged


def run_heatmap_pipeline(
    output_path: Path = OUTPUT_PATH,
    *,
    api_key: str | None = None,
    hours: int = DEFAULT_HOURS,
    fetcher: Callable[..., tuple[dict[str, Any], str]] | None = None,
    probe_venues: bool = True,
) -> tuple[dict[str, Any], bool]:
    """Execute heatmap collection, preserving prior valid data on error.

    Returns:
        (output_dict, succeeded_boolean)
    """
    attempt_utc = utc_now_iso()
    existing = load_existing_heatmap(output_path)
    has_prior_valid = isinstance(existing.get("heatmap"), dict) and bool(
        (existing["heatmap"] or {}).get("times")
    )

    resolved_key = (
        api_key if api_key is not None else os.environ.get("BLOCKMETRIC_API_KEY", "")
    ).strip()
    key_present = bool(resolved_key)
    key_length = len(resolved_key)
    print(
        f"[Orderbook-Heatmap] BLOCKMETRIC_API_KEY present={key_present} length={key_length}",
        flush=True,
    )
    session = requests.Session()

    try:
        if not key_present:
            raise RuntimeError("BLOCKMETRIC_API_KEY is missing or empty")

        fn_fetch = fetcher or (
            lambda venue=None, retries=MAX_RETRIES: fetch_blockmetric_json(
                session, resolved_key, hours=hours, venue=venue, max_retries=retries
            )
        )

        raw_all, auth_used = fn_fetch(venue=None, retries=MAX_RETRIES)
        parsed_all = parse_and_validate_heatmap(raw_all)
        # Shorter window => lower price grid after a crash; merge to extend coverage.
        try:
            raw_short, _ = fetch_blockmetric_json(
                session, resolved_key, hours=168, venue=None, max_retries=PER_VENUE_MAX_RETRIES
            ) if fetcher is None else (None, None)
            if raw_short is not None:
                parsed_all = merge_price_range(parsed_all, parse_and_validate_heatmap(raw_short))
        except Exception:
            pass  # primary window alone is still valid data
        parsed_all = merge_current_book(parsed_all)
        diag_all = parsed_all["diagnostics"]

        venues_data: dict[str, Any] = {}
        available_venues = ["all"]
        per_venue_notes: list[str] = []

        if probe_venues and parsed_all["venues"]:
            venue_lookup = {str(v).lower(): str(v) for v in parsed_all["venues"] if str(v).lower() != "all"}
            candidate_venues = [venue_lookup[cv] for cv in CORE_VENUES if cv in venue_lookup]
            if not candidate_venues:
                candidate_venues = [v for v in parsed_all["venues"] if str(v).lower() != "all"][:5]
            for v in candidate_venues:
                if fetcher is None:
                    time.sleep(PER_VENUE_SLEEP_SEC)
                try:
                    raw_v, _ = fn_fetch(venue=v, retries=PER_VENUE_MAX_RETRIES)
                    parsed_v = parse_and_validate_heatmap(raw_v)
                    dv = parsed_v["diagnostics"]
                    is_single_venue_label = [x.lower() for x in parsed_v["venues"]] == [v.lower()]
                    is_distinct_totals = (
                        abs(dv["bid_sum"] - diag_all["bid_sum"]) > 1e-3
                        or abs(dv["ask_sum"] - diag_all["ask_sum"]) > 1e-3
                    )
                    if is_single_venue_label or is_distinct_totals:
                        venues_data[v] = {
                            "coin": parsed_v["coin"],
                            "venues": parsed_v["venues"],
                            "times": parsed_v["times"],
                            "prices": parsed_v["prices"],
                            "bid": parsed_v["bid"],
                            "ask": parsed_v["ask"],
                            "mid": parsed_v["mid"],
                            "candles": parsed_v["candles"],
                            "depth": parsed_v["depth"],
                            "walls": (parsed_v["walls"] or [])[:30],
                            "col_ms": parsed_v["col_ms"],
                            "row_step": parsed_v["row_step"],
                            "max_usd": parsed_v["max_usd"],
                            "source_updated_at": parsed_v["source_updated_at"],
                            "matrix_order": parsed_v["matrix_order"],
                            "diagnostics": dv,
                        }
                        available_venues.append(v)
                    else:
                        per_venue_notes.append(
                            f"{v}: API returned identical aggregate totals (venue filter ignored)"
                        )
                except Exception as v_exc:
                    per_venue_notes.append(
                        f"{v}: probe failed ({sanitize_error_text(str(v_exc), resolved_key)})"
                    )

        per_venue_supported = len(venues_data) > 0
        output = {
            "metadata": {
                "project": "btc-monitor",
                "module": "orderbook_heatmap",
                "endpoint": f"{API_URL}?hours={hours}",
                "auth_header": auth_used,
                "key_present": key_present,
                "key_length": key_length,
                "status": "ok",
                "error_type": None,
                "last_success_utc": attempt_utc,
                "last_attempt_utc": attempt_utc,
                "last_error": None,
                "source_updated_at": parsed_all["source_updated_at"],
                "attribution": parsed_all["attribution"] or "Data by Blockmetric",
                "plan": parsed_all["plan"],
                "unit_confirmed": parsed_all["unit_confirmed"],
                "unit_label": parsed_all["unit_label"],
                "per_venue_supported": per_venue_supported,
                "available_venues": available_venues,
                "per_venue_probe_notes": per_venue_notes,
                "diagnostics": diag_all,
            },
            "heatmap": {
                "coin": parsed_all["coin"],
                "venues": parsed_all["venues"],
                "times": parsed_all["times"],
                "prices": parsed_all["prices"],
                "bid": parsed_all["bid"],
                "ask": parsed_all["ask"],
                "mid": parsed_all["mid"],
                "candles": parsed_all["candles"],
                "depth": parsed_all["depth"],
                "walls": parsed_all["walls"],
                "col_ms": parsed_all["col_ms"],
                "row_step": parsed_all["row_step"],
                "max_usd": parsed_all["max_usd"],
                "source_updated_at": parsed_all["source_updated_at"],
                "matrix_order": parsed_all["matrix_order"],
            },
            "venues_data": venues_data,
        }
        byte_size = save_json_atomic(output_path, output)
        output["metadata"]["output_bytes"] = byte_size
        return output, True

    except Exception as exc:
        err_msg = sanitize_error_text(str(exc), resolved_key)
        err_type = classify_error_type(err_msg)
        prev_meta = existing.get("metadata") if isinstance(existing.get("metadata"), dict) else {}
        preserved = {
            "metadata": {
                **prev_meta,
                "project": "btc-monitor",
                "module": "orderbook_heatmap",
                "endpoint": f"{API_URL}?hours={hours}",
                "key_present": key_present,
                "key_length": key_length,
                "status": "error",
                "error_type": err_type,
                "last_success_utc": prev_meta.get("last_success_utc"),
                "last_attempt_utc": attempt_utc,
                "last_error": err_msg,
                "preserved_previous_data": has_prior_valid,
            },
            "heatmap": existing.get("heatmap") if has_prior_valid else None,
            "venues_data": existing.get("venues_data") if has_prior_valid else {},
        }
        save_json_atomic(output_path, preserved)
        return preserved, False


def main() -> None:
    """CLI entry point."""
    result, ok = run_heatmap_pipeline(OUTPUT_PATH)
    meta = result["metadata"]
    print(
        f"[Orderbook-Heatmap] status={meta.get('status')} "
        f"last_success_utc={meta.get('last_success_utc')} "
        f"last_error={meta.get('last_error')}"
    )
    if ok:
        diag = meta.get("diagnostics") or {}
        print(
            f"[Orderbook-Heatmap] size={meta.get('output_bytes', 0) / 1024:.1f} KB "
            f"order={diag.get('matrix_order')} "
            f"times={diag.get('times_length')} prices={diag.get('prices_length')} "
            f"bid_nz={diag.get('bid_nonzero_count')} ask_nz={diag.get('ask_nonzero_count')} "
            f"venues={meta.get('available_venues')} unit_confirmed={meta.get('unit_confirmed')}"
        )
    else:
        if not meta.get("preserved_previous_data"):
            sys.exit(1)


if __name__ == "__main__":
    main()
