"""BTC Monitor Phase 1 data collection and incremental update pipeline.

Collects free, unauthenticated market data for:
1. BTC Price (Binance BTCUSDT & Coinbase BTC-USD, 1d >= 180d and 1h >= 7d)
2. Coinbase Premium (approximate USD/USDT premium, daily close + hourly)
3. Spot CVD (Binance historical baseline + recent aggTrades with breakpoint resumption)
4. BTC Spot ETF Net Flows (TFTC daily total and per-ETF breakdown)

Outputs atomic JSON to data/data.json with strict null semantics for missing data,
timestamp/date/aggTradeId deduplication, and fault-tolerant per-source fallback.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
import json
import math
import os
from pathlib import Path
import time
from typing import Any, Callable

import requests
from requests.adapters import HTTPAdapter

ROOT_DIR = Path(__file__).resolve().parent.parent
DATA_PATH = ROOT_DIR / "data" / "data.json"

BINANCE_BASE_URLS = (
    "https://data-api.binance.vision",
    "https://api.binance.com",
)
BINANCE_VISION_ARCHIVE_TEMPLATE = (
    "https://data.binance.vision/data/spot/daily/aggTrades/BTCUSDT/"
    "BTCUSDT-aggTrades-{date}.zip"
)
COINBASE_CANDLES_URL = "https://api.exchange.coinbase.com/products/BTC-USD/candles"
COINBASE_TICKER_URL = "https://api.exchange.coinbase.com/products/BTC-USD/ticker"
TFTC_ETF_URL = "https://www.tftc.io/bitcoin-etf-flows/data.json"

DAILY_LOOKBACK_DAYS = 180
CVD_DAILY_LOOKBACK_DAYS = 730
HOURLY_LOOKBACK_DAYS = 7

CANDLE_MAX_TS_DIFF_SEC = 60.0
REALTIME_MAX_TS_DIFF_SEC = 10.0
PREMIUM_ANOMALY_ABS_PCT = 0.50

DEFAULT_MAX_AGG_REQUESTS = int(os.getenv("CVD_MAX_AGG_REQUESTS", "1800"))
DEFAULT_MAX_AGG_SECONDS = float(os.getenv("CVD_MAX_AGG_SECONDS", "120"))
AGG_WORKERS = int(os.getenv("CVD_AGG_WORKERS", "10"))
VISION_ARCHIVE_MAX_EST_SECONDS = float(os.getenv("CVD_ARCHIVE_MAX_SECONDS", "30"))

COINBASE_PREMIUM_NOTE = (
    "Approximate USD/USDT premium: (Coinbase BTC-USD - Binance BTC-USDT) / "
    "Binance BTC-USDT * 100% (without USDT/USD FX adjustment)."
)

USER_AGENT = (
    "Mozilla/5.0 (compatible; BTCMonitor/1.0; +https://github.com/fabaoin/btc-monitor)"
)


def utc_now() -> datetime:
    """Return the current UTC datetime."""
    return datetime.now(timezone.utc)


def floor_to_day(dt: datetime) -> datetime:
    """Floor a UTC datetime to 00:00:00Z."""
    dt_utc = dt.astimezone(timezone.utc)
    return dt_utc.replace(hour=0, minute=0, second=0, microsecond=0)


def floor_to_hour(dt: datetime) -> datetime:
    """Floor a UTC datetime to the start of its UTC hour."""
    dt_utc = dt.astimezone(timezone.utc)
    return dt_utc.replace(minute=0, second=0, microsecond=0)


def ms_to_iso_utc(ms: int) -> str:
    """Convert epoch milliseconds to UTC ISO-8601 string."""
    return datetime.fromtimestamp(ms / 1000.0, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def ms_to_hour_iso(ms: int) -> str:
    """Floor epoch milliseconds to UTC hour ISO-8601 string."""
    sec = (ms // 3_600_000) * 3_600
    return datetime.fromtimestamp(sec, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def ms_to_date_utc(ms: int) -> str:
    """Convert epoch milliseconds to UTC YYYY-MM-DD."""
    return datetime.fromtimestamp(ms / 1000.0, tz=timezone.utc).strftime("%Y-%m-%d")


def parse_iso_to_ms(iso_str: str | None) -> int | None:
    """Parse UTC ISO-8601 string (including nanosecond precision) into epoch milliseconds."""
    if not iso_str or not isinstance(iso_str, str):
        return None
    s = iso_str.strip()
    if not s:
        return None
    try:
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        if "." in s:
            dot_idx = s.index(".")
            tz_idx = max(s.find("+", dot_idx), s.find("-", dot_idx))
            if tz_idx == -1:
                frac = s[dot_idx + 1 :]
                tz_part = ""
            else:
                frac = s[dot_idx + 1 : tz_idx]
                tz_part = s[tz_idx:]
            frac = "".join(ch for ch in frac if ch.isdigit())[:6].ljust(6, "0")
            s = f"{s[:dot_idx]}.{frac}{tz_part}"
        return int(datetime.fromisoformat(s).timestamp() * 1000)
    except Exception:
        return None


def iso_to_ms(iso_str: str) -> int:
    """Parse UTC ISO-8601 string into epoch milliseconds."""
    ms = parse_iso_to_ms(iso_str)
    if ms is None:
        raise ValueError(f"Invalid ISO timestamp: {iso_str!r}")
    return ms


def to_float_or_none(val: Any) -> float | None:
    """Convert numeric value to finite float, returning None if missing or non-finite."""
    if val is None or isinstance(val, bool):
        return None
    try:
        num = float(val)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(num):
        return None
    return num


def round_or_none(val: float | None, digits: int) -> float | None:
    """Round a float if present, preserving None."""
    if val is None:
        return None
    return round(val, digits)


def build_http_session() -> requests.Session:
    """Create a pooled HTTP session with standard headers."""
    session = requests.Session()
    adapter = HTTPAdapter(pool_connections=16, pool_maxsize=16)
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    session.headers.update({"User-Agent": USER_AGENT})
    return session


def request_with_retry(
    session: requests.Session,
    method: str,
    url: str,
    *,
    params: dict[str, Any] | None = None,
    timeout: float = 20.0,
    max_retries: int = 4,
    stream: bool = False,
) -> requests.Response:
    """Perform an HTTP request with exponential backoff and rate-limit handling."""
    last_exc: Exception | None = None
    for attempt in range(max_retries):
        try:
            resp = session.request(method, url, params=params, timeout=timeout, stream=stream)
            if resp.status_code in (429, 418) or 500 <= resp.status_code < 600:
                retry_after = resp.headers.get("Retry-After")
                if retry_after and retry_after.isdigit():
                    delay = min(float(retry_after), 30.0)
                else:
                    delay = min(1.5 * (2**attempt), 20.0)
                resp.close()
                if attempt < max_retries - 1:
                    time.sleep(delay)
                    continue
                resp.raise_for_status()
            resp.raise_for_status()
            return resp
        except requests.RequestException as exc:
            last_exc = exc
            if isinstance(exc, requests.HTTPError) and exc.response is not None:
                status = exc.response.status_code
                if status in (400, 401, 403, 404, 451):
                    raise
            if attempt < max_retries - 1:
                time.sleep(min(1.0 * (2**attempt), 10.0))
            else:
                raise
    assert last_exc is not None
    raise last_exc


def binance_get_json(
    session: requests.Session,
    path: str,
    params: dict[str, Any],
    *,
    timeout: float = 15.0,
) -> tuple[Any, dict[str, str], str]:
    """Query Binance REST API across fallback base URLs."""
    errors: list[str] = []
    for base_url in BINANCE_BASE_URLS:
        url = f"{base_url}{path}"
        try:
            resp = request_with_retry(session, "GET", url, params=params, timeout=timeout)
            return resp.json(), dict(resp.headers), base_url
        except Exception as exc:
            errors.append(f"{base_url}: {exc}")
    raise RuntimeError("All Binance endpoints failed: " + " | ".join(errors))


def fetch_binance_klines(
    session: requests.Session,
    interval: str,
    start_ms: int,
    end_ms: int | None = None,
) -> tuple[list[dict[str, Any]], dict[str, dict[str, float]], str]:
    """Fetch paginated Binance BTCUSDT klines from start_ms ascending.

    Returns:
        (ohlcv_records, taker_volume_by_timestamp_or_date, base_url_used)
    """
    records_by_ts: dict[int, dict[str, Any]] = {}
    taker_by_key: dict[str, dict[str, float]] = {}
    cursor_ms = start_ms
    used_base_url = BINANCE_BASE_URLS[0]

    while True:
        params: dict[str, Any] = {
            "symbol": "BTCUSDT",
            "interval": interval,
            "startTime": cursor_ms,
            "limit": 1000,
        }
        if end_ms is not None:
            params["endTime"] = end_ms
        raw, _, used_base_url = binance_get_json(session, "/api/v3/klines", params)
        captured_ms = int(time.time() * 1000)
        if not raw:
            break

        period_ms = 86_400_000 if interval == "1d" else 3_600_000
        for row in raw:
            open_ms = int(row[0])
            close_time_ms = int(row[6])
            close_boundary_ms = open_ms + period_ms
            is_closed = captured_ms > close_time_ms
            price_ts_ms = close_boundary_ms if is_closed else captured_ms
            ts_iso = ms_to_iso_utc(open_ms)
            date_str = ms_to_date_utc(open_ms)
            vol = float(row[5])
            taker_buy = float(row[9])
            records_by_ts[open_ms] = {
                "date": date_str,
                "timestamp": ts_iso,
                "timestamp_ms": open_ms,
                "price_ts": ms_to_iso_utc(price_ts_ms),
                "price_ts_ms": price_ts_ms,
                "is_closed": is_closed,
                "open": float(row[1]),
                "high": float(row[2]),
                "low": float(row[3]),
                "close": float(row[4]),
                "volume": vol,
                "quote_volume": float(row[7]),
                "trades": int(row[8]),
            }
            key = date_str if interval == "1d" else ts_iso
            taker_by_key[key] = {
                "volume_btc": vol,
                "taker_buy_btc": taker_buy,
                "taker_sell_btc": max(0.0, vol - taker_buy),
                "net_btc": 2.0 * taker_buy - vol,
            }

        last_open_ms = int(raw[-1][0])
        if len(raw) < 1000 or last_open_ms < cursor_ms:
            break
        cursor_ms = last_open_ms + 1
        if end_ms is not None and cursor_ms > end_ms:
            break

    ordered = [records_by_ts[k] for k in sorted(records_by_ts)]
    return ordered, taker_by_key, used_base_url


def fetch_coinbase_candles(
    session: requests.Session,
    granularity: int,
    start_dt: datetime,
    end_dt: datetime,
) -> list[dict[str, Any]]:
    """Fetch Coinbase BTC-USD candles with pagination and ascending sort.

    Coinbase Exchange API returns rows in newest-first order:
    [time_sec, low, high, open, close, volume]
    """
    records_by_ts: dict[int, dict[str, Any]] = {}
    step_seconds = granularity * 290
    chunk_end = end_dt

    while chunk_end > start_dt:
        chunk_start = max(start_dt, chunk_end - timedelta(seconds=step_seconds))
        params = {
            "granularity": granularity,
            "start": chunk_start.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "end": chunk_end.strftime("%Y-%m-%dT%H:%M:%SZ"),
        }
        resp = request_with_retry(session, "GET", COINBASE_CANDLES_URL, params=params, timeout=20.0)
        captured_ms = int(time.time() * 1000)
        rows = resp.json()
        if not isinstance(rows, list):
            raise ValueError(f"Unexpected Coinbase response type: {type(rows).__name__}")

        period_ms = granularity * 1000
        for row in rows:
            ts_sec = int(row[0])
            ts_ms = ts_sec * 1000
            close_boundary_ms = ts_ms + period_ms
            is_closed = captured_ms >= close_boundary_ms
            price_ts_ms = close_boundary_ms if is_closed else captured_ms
            low_p = float(row[1])
            high_p = float(row[2])
            open_p = float(row[3])
            close_p = float(row[4])
            vol = float(row[5])
            records_by_ts[ts_ms] = {
                "date": ms_to_date_utc(ts_ms),
                "timestamp": ms_to_iso_utc(ts_ms),
                "timestamp_ms": ts_ms,
                "price_ts": ms_to_iso_utc(price_ts_ms),
                "price_ts_ms": price_ts_ms,
                "is_closed": is_closed,
                "open": open_p,
                "high": high_p,
                "low": low_p,
                "close": close_p,
                "volume": vol,
            }

        chunk_end = chunk_start
        if chunk_end > start_dt:
            time.sleep(0.15)

    start_ms = int(start_dt.timestamp() * 1000)
    return [records_by_ts[k] for k in sorted(records_by_ts) if k >= start_ms]


def merge_dedup_records(
    existing: list[dict[str, Any]],
    incoming: list[dict[str, Any]],
    key_field: str,
    min_key: str | None = None,
) -> list[dict[str, Any]]:
    """Merge existing and incoming records by unique key_field, sorted ascending."""
    merged: dict[str, dict[str, Any]] = {}
    for rec in existing:
        key = rec.get(key_field)
        if key:
            merged[str(key)] = rec
    for rec in incoming:
        key = rec.get(key_field)
        if key:
            merged[str(key)] = rec

    keys = sorted(merged.keys())
    if min_key is not None:
        keys = [k for k in keys if k >= min_key]
    return [merged[k] for k in keys]


def _evaluate_premium_pair(
    bn_price: float | None,
    cb_price: float | None,
    bn_ts_ms: int | None,
    cb_ts_ms: int | None,
    max_diff_sec: float,
) -> dict[str, Any]:
    """Evaluate a Coinbase/Binance price pair with timestamp diff & anomaly isolation."""
    ts_diff_sec: float | None = None
    if bn_ts_ms is not None and cb_ts_ms is not None:
        ts_diff_sec = round(abs(cb_ts_ms - bn_ts_ms) / 1000.0, 3)

    if bn_price is None or cb_price is None or bn_price == 0.0:
        return {
            "ts_diff_sec": ts_diff_sec,
            "premium_usd": None,
            "premium_pct": None,
            "raw_premium_usd": None,
            "raw_premium_pct": None,
            "is_anomaly": False,
            "anomaly_reason": None,
            "missing_reason": "missing_price",
        }

    if ts_diff_sec is None or ts_diff_sec > max_diff_sec:
        return {
            "ts_diff_sec": ts_diff_sec,
            "premium_usd": None,
            "premium_pct": None,
            "raw_premium_usd": None,
            "raw_premium_pct": None,
            "is_anomaly": False,
            "anomaly_reason": None,
            "missing_reason": "timestamp_mismatch",
        }

    raw_usd = round(cb_price - bn_price, 4)
    raw_pct = round((cb_price - bn_price) / bn_price * 100.0, 6)
    if abs(raw_pct) > PREMIUM_ANOMALY_ABS_PCT:
        return {
            "ts_diff_sec": ts_diff_sec,
            "premium_usd": None,
            "premium_pct": None,
            "raw_premium_usd": raw_usd,
            "raw_premium_pct": raw_pct,
            "is_anomaly": True,
            "anomaly_reason": "abs_premium_gt_0.50pct",
            "missing_reason": None,
        }

    return {
        "ts_diff_sec": ts_diff_sec,
        "premium_usd": raw_usd,
        "premium_pct": raw_pct,
        "raw_premium_usd": raw_usd,
        "raw_premium_pct": raw_pct,
        "is_anomaly": False,
        "anomaly_reason": None,
        "missing_reason": None,
    }


def fetch_realtime_ticker_snapshot(session: requests.Session) -> dict[str, Any]:
    """Concurrently fetch Binance BTCUSDT and Coinbase BTC-USD ticker snapshots."""
    fetched_dt = utc_now()
    fetched_at_utc = fetched_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    fetched_ms = int(fetched_dt.timestamp() * 1000)

    def _fetch_bn() -> dict[str, Any]:
        payload, _, base_url = binance_get_json(
            session, "/api/v3/ticker/24hr", {"symbol": "BTCUSDT"}, timeout=10.0
        )
        cap_ms = int(time.time() * 1000)
        close_ms = int(payload.get("closeTime") or cap_ms)
        return {
            "price": to_float_or_none(payload.get("lastPrice")),
            "ts_ms": close_ms,
            "endpoint": base_url,
        }

    def _fetch_cb() -> dict[str, Any]:
        resp = request_with_retry(session, "GET", COINBASE_TICKER_URL, timeout=10.0)
        cap_ms = int(time.time() * 1000)
        payload = resp.json()
        ts_ms = parse_iso_to_ms(payload.get("time")) or cap_ms
        return {
            "price": to_float_or_none(payload.get("price")),
            "ts_ms": ts_ms,
        }

    bn_res: dict[str, Any] | None = None
    cb_res: dict[str, Any] | None = None
    errors: list[str] = []

    with ThreadPoolExecutor(max_workers=2) as pool:
        fut_bn = pool.submit(_fetch_bn)
        fut_cb = pool.submit(_fetch_cb)
        try:
            bn_res = fut_bn.result()
        except Exception as exc:
            errors.append(f"binance_ticker: {exc}")
        try:
            cb_res = fut_cb.result()
        except Exception as exc:
            errors.append(f"coinbase_ticker: {exc}")

    bn_price = bn_res.get("price") if bn_res else None
    cb_price = cb_res.get("price") if cb_res else None
    bn_ts_ms = bn_res.get("ts_ms") if bn_res else None
    cb_ts_ms = cb_res.get("ts_ms") if cb_res else None
    bn_ts = ms_to_iso_utc(bn_ts_ms) if bn_ts_ms is not None else None
    cb_ts = ms_to_iso_utc(cb_ts_ms) if cb_ts_ms is not None else None

    eval_res = _evaluate_premium_pair(
        bn_price, cb_price, bn_ts_ms, cb_ts_ms, REALTIME_MAX_TS_DIFF_SEC
    )
    status = "ok" if (bn_res and cb_res and eval_res["missing_reason"] is None) else (
        "partial_or_mismatch" if (bn_res or cb_res) else "error"
    )
    return {
        "fetched_at_utc": fetched_at_utc,
        "fetched_at_ms": fetched_ms,
        "status": status,
        "errors": errors,
        "binance_price": bn_price,
        "coinbase_price": cb_price,
        "binance_ts": bn_ts,
        "coinbase_ts": cb_ts,
        "binance_ts_ms": bn_ts_ms,
        "coinbase_ts_ms": cb_ts_ms,
        **eval_res,
    }


def _resolve_candle_price_ts_ms(
    row: dict[str, Any] | None,
    open_ms: int | None,
    period_ms: int,
    now_ms: int,
    fallback_ms: int,
) -> int | None:
    """Resolve effective price timestamp in ms for a candle row."""
    if not row:
        return None
    raw_ts_ms = row.get("price_ts_ms")
    if isinstance(raw_ts_ms, (int, float)) and math.isfinite(raw_ts_ms):
        ts_ms = int(raw_ts_ms)
        if open_ms is not None:
            close_boundary_ms = open_ms + period_ms
            if row.get("is_closed") and now_ms >= close_boundary_ms:
                return close_boundary_ms
        return ts_ms

    parsed_ts = parse_iso_to_ms(row.get("price_ts"))
    if parsed_ts is not None:
        return parsed_ts

    # Legacy rows without price_ts: closed periods share exact UTC close boundary.
    if open_ms is not None:
        close_boundary_ms = open_ms + period_ms
        if now_ms >= close_boundary_ms:
            return close_boundary_ms
    return fallback_ms


def _row_open_ms(row: dict[str, Any] | None, fallback_iso: str | None = None) -> int | None:
    """Extract candle open timestamp in ms."""
    if row:
        ts_ms = row.get("timestamp_ms")
        if isinstance(ts_ms, (int, float)) and math.isfinite(ts_ms):
            return int(ts_ms)
        ts = row.get("timestamp")
        if ts:
            parsed = parse_iso_to_ms(str(ts))
            if parsed is not None:
                return parsed
        d = row.get("date")
        if d:
            parsed = parse_iso_to_ms(f"{d}T00:00:00Z")
            if parsed is not None:
                return parsed
    if fallback_iso:
        return parse_iso_to_ms(fallback_iso)
    return None


def compute_coinbase_premium(
    binance_daily: list[dict[str, Any]],
    coinbase_daily: list[dict[str, Any]],
    binance_hourly: list[dict[str, Any]],
    coinbase_hourly: list[dict[str, Any]],
    *,
    realtime_snapshot: dict[str, Any] | None = None,
    now_dt: datetime | None = None,
    fallback_captured_utc: str | None = None,
) -> dict[str, Any]:
    """Compute Coinbase vs Binance approximate USD/USDT premium for 1h and 1d."""
    ref_dt = now_dt or utc_now()
    now_ms = int(ref_dt.timestamp() * 1000)
    fallback_ms = parse_iso_to_ms(fallback_captured_utc) or now_ms

    rt_valid_pair = bool(
        realtime_snapshot
        and to_float_or_none(realtime_snapshot.get("binance_price")) is not None
        and to_float_or_none(realtime_snapshot.get("coinbase_price")) is not None
        and realtime_snapshot.get("binance_ts_ms") is not None
        and realtime_snapshot.get("coinbase_ts_ms") is not None
    )
    rt_bn_ms = int(realtime_snapshot["binance_ts_ms"]) if rt_valid_pair else None
    rt_cb_ms = int(realtime_snapshot["coinbase_ts_ms"]) if rt_valid_pair else None
    rt_anchor_ms = max(rt_bn_ms, rt_cb_ms) if rt_valid_pair else None
    rt_hour_iso = ms_to_hour_iso(rt_anchor_ms) if rt_anchor_ms is not None else None
    rt_date_str = ms_to_date_utc(rt_anchor_ms) if rt_anchor_ms is not None else None

    bn_h = {r["timestamp"]: r for r in binance_hourly}
    cb_h = {r["timestamp"]: r for r in coinbase_hourly}
    all_h_ts = sorted(set(bn_h.keys()) | set(cb_h.keys()))

    hourly_records: list[dict[str, Any]] = []
    hourly_pcts_by_date: dict[str, list[float]] = {}

    for ts in all_h_ts:
        bn_row = bn_h.get(ts)
        cb_row = cb_h.get(ts)
        open_ms = _row_open_ms(bn_row or cb_row, ts)
        date_str = (bn_row or cb_row)["date"]
        is_closed = bool(open_ms is not None and now_ms >= open_ms + 3_600_000)
        is_intraday = not is_closed

        use_rt = bool(is_intraday and rt_valid_pair and rt_hour_iso == ts)
        if use_rt and realtime_snapshot is not None:
            bn_close = to_float_or_none(realtime_snapshot.get("binance_price"))
            cb_close = to_float_or_none(realtime_snapshot.get("coinbase_price"))
            bn_ts_ms = rt_bn_ms
            cb_ts_ms = rt_cb_ms
            max_diff = REALTIME_MAX_TS_DIFF_SEC
            price_source = "realtime_snapshot"
        else:
            bn_close = to_float_or_none(bn_row.get("close")) if bn_row else None
            cb_close = to_float_or_none(cb_row.get("close")) if cb_row else None
            bn_ts_ms = _resolve_candle_price_ts_ms(bn_row, open_ms, 3_600_000, now_ms, fallback_ms)
            cb_ts_ms = _resolve_candle_price_ts_ms(cb_row, open_ms, 3_600_000, now_ms, fallback_ms)
            max_diff = CANDLE_MAX_TS_DIFF_SEC
            price_source = "candle_close" if is_closed else "candle_intraday"

        ev = _evaluate_premium_pair(bn_close, cb_close, bn_ts_ms, cb_ts_ms, max_diff)
        if ev["premium_pct"] is not None and not ev["is_anomaly"]:
            hourly_pcts_by_date.setdefault(date_str, []).append(ev["premium_pct"])

        hourly_records.append(
            {
                "timestamp": ts,
                "date": date_str,
                "binance_close": bn_close,
                "coinbase_close": cb_close,
                "binance_ts": ms_to_iso_utc(bn_ts_ms) if bn_ts_ms is not None else None,
                "coinbase_ts": ms_to_iso_utc(cb_ts_ms) if cb_ts_ms is not None else None,
                "ts_diff_sec": ev["ts_diff_sec"],
                "is_closed": is_closed,
                "is_intraday": is_intraday,
                "price_source": price_source,
                "premium_usd": ev["premium_usd"],
                "premium_pct": ev["premium_pct"],
                "raw_premium_usd": ev["raw_premium_usd"],
                "raw_premium_pct": ev["raw_premium_pct"],
                "is_anomaly": ev["is_anomaly"],
                "anomaly_reason": ev["anomaly_reason"],
                "missing_reason": ev["missing_reason"],
            }
        )

    bn_d = {r["date"]: r for r in binance_daily}
    cb_d = {r["date"]: r for r in coinbase_daily}
    all_dates = sorted(set(bn_d.keys()) | set(cb_d.keys()))

    daily_records: list[dict[str, Any]] = []
    for d in all_dates:
        bn_row = bn_d.get(d)
        cb_row = cb_d.get(d)
        open_ms = _row_open_ms(bn_row or cb_row, f"{d}T00:00:00Z")
        is_closed = bool(open_ms is not None and now_ms >= open_ms + 86_400_000)
        is_intraday = not is_closed

        use_rt = bool(is_intraday and rt_valid_pair and rt_date_str == d)
        if use_rt and realtime_snapshot is not None:
            bn_close = to_float_or_none(realtime_snapshot.get("binance_price"))
            cb_close = to_float_or_none(realtime_snapshot.get("coinbase_price"))
            bn_ts_ms = rt_bn_ms
            cb_ts_ms = rt_cb_ms
            max_diff = REALTIME_MAX_TS_DIFF_SEC
            price_source = "realtime_snapshot"
        else:
            bn_close = to_float_or_none(bn_row.get("close")) if bn_row else None
            cb_close = to_float_or_none(cb_row.get("close")) if cb_row else None
            bn_ts_ms = _resolve_candle_price_ts_ms(bn_row, open_ms, 86_400_000, now_ms, fallback_ms)
            cb_ts_ms = _resolve_candle_price_ts_ms(cb_row, open_ms, 86_400_000, now_ms, fallback_ms)
            max_diff = CANDLE_MAX_TS_DIFF_SEC
            price_source = "candle_close" if is_closed else "candle_intraday"

        ev = _evaluate_premium_pair(bn_close, cb_close, bn_ts_ms, cb_ts_ms, max_diff)
        h_pcts = list(hourly_pcts_by_date.get(d, []))
        if is_intraday and ev["premium_pct"] is not None and not ev["is_anomaly"]:
            h_pcts.append(ev["premium_pct"])

        daily_records.append(
            {
                "date": d,
                "binance_close": bn_close,
                "coinbase_close": cb_close,
                "binance_ts": ms_to_iso_utc(bn_ts_ms) if bn_ts_ms is not None else None,
                "coinbase_ts": ms_to_iso_utc(cb_ts_ms) if cb_ts_ms is not None else None,
                "ts_diff_sec": ev["ts_diff_sec"],
                "is_closed": is_closed,
                "is_intraday": is_intraday,
                "price_source": price_source,
                "premium_usd": ev["premium_usd"],
                "premium_pct": ev["premium_pct"],
                "raw_premium_usd": ev["raw_premium_usd"],
                "raw_premium_pct": ev["raw_premium_pct"],
                "is_anomaly": ev["is_anomaly"],
                "anomaly_reason": ev["anomaly_reason"],
                "missing_reason": ev["missing_reason"],
                "intraday_high_premium_pct": max(h_pcts) if h_pcts else None,
                "intraday_low_premium_pct": min(h_pcts) if h_pcts else None,
            }
        )

    return {
        "formula": "(Coinbase BTC-USD - Binance BTC-USDT) / Binance BTC-USDT * 100%",
        "is_approximate_usd_usdt_premium": True,
        "note": COINBASE_PREMIUM_NOTE,
        "alignment_policy": {
            "candle_max_ts_diff_sec": CANDLE_MAX_TS_DIFF_SEC,
            "realtime_max_ts_diff_sec": REALTIME_MAX_TS_DIFF_SEC,
            "anomaly_abs_pct_threshold": PREMIUM_ANOMALY_ABS_PCT,
        },
        "realtime_snapshot": realtime_snapshot,
        "daily": daily_records,
        "hourly": hourly_records,
    }


def aggregate_agg_trades(
    trades: list[dict[str, Any]],
    last_processed_id: int | None = None,
) -> tuple[dict[str, dict[str, Any]], int | None, int | None, int]:
    """Aggregate Binance aggTrades into UTC hourly active buy/sell/net buckets.

    Strictly follows Binance convention:
      - m == False: buyer is taker -> active buy (+qty)
      - m == True:  buyer is maker -> seller is taker -> active sell (-qty)
    Deduplicates using strictly increasing aggTradeId (`a > cursor_id`).
    """
    cursor_id = last_processed_id if last_processed_id is not None else -1
    max_time_ms: int | None = None
    processed_count = 0
    buckets: dict[str, dict[str, Any]] = {}

    for tr in sorted(trades, key=lambda item: int(item["a"])):
        tid = int(tr["a"])
        if tid <= cursor_id:
            continue
        cursor_id = tid
        qty = float(tr["q"])
        ts_ms = int(tr["T"])
        is_buyer_maker = bool(tr["m"])

        hour_iso = ms_to_hour_iso(ts_ms)
        bucket = buckets.get(hour_iso)
        if bucket is None:
            bucket = {
                "buy_volume_btc": 0.0,
                "sell_volume_btc": 0.0,
                "net_volume_btc": 0.0,
                "trade_count": 0,
            }
            buckets[hour_iso] = bucket

        if is_buyer_maker:
            bucket["sell_volume_btc"] += qty
            bucket["net_volume_btc"] -= qty
        else:
            bucket["buy_volume_btc"] += qty
            bucket["net_volume_btc"] += qty
        bucket["trade_count"] += 1

        processed_count += 1
        if max_time_ms is None or ts_ms > max_time_ms:
            max_time_ms = ts_ms

    final_max_id = cursor_id if processed_count > 0 else last_processed_id
    return buckets, final_max_id, max_time_ms, processed_count


def probe_vision_archive_speed(session: requests.Session, probe_date: str) -> dict[str, Any]:
    """Probe data.binance.vision daily aggTrades zip speed to assess 180d feasibility."""
    url = BINANCE_VISION_ARCHIVE_TEMPLATE.format(date=probe_date)
    try:
        head = session.head(url, timeout=6.0)
        if head.status_code != 200:
            return {
                "feasible": False,
                "reason": f"Archive HEAD returned HTTP {head.status_code} for {probe_date}",
            }
        content_length = int(head.headers.get("Content-Length") or 0)
        start = time.monotonic()
        with session.get(url, stream=True, timeout=8.0) as resp:
            resp.raise_for_status()
            downloaded = 0
            for chunk in resp.iter_content(chunk_size=65536):
                if not chunk:
                    continue
                downloaded += len(chunk)
                if downloaded >= 262_144 or (time.monotonic() - start) >= 5.0:
                    break
        elapsed = max(time.monotonic() - start, 0.001)
        bps = downloaded / elapsed
        mbps = bps / 1_000_000.0
        est_180d_sec = (content_length * DAILY_LOOKBACK_DAYS / bps) if content_length > 0 else 9999.0
        feasible = est_180d_sec <= VISION_ARCHIVE_MAX_EST_SECONDS
        reason = (
            f"Archive probe {probe_date}: {content_length / 1e6:.1f} MB/day at "
            f"{mbps:.2f} MB/s (~{est_180d_sec:.0f}s est. for {DAILY_LOOKBACK_DAYS}d; "
            f"budget {VISION_ARCHIVE_MAX_EST_SECONDS:.0f}s)"
        )
        return {
            "feasible": feasible,
            "reason": reason,
            "probe_date": probe_date,
            "daily_mb": round(content_length / 1e6, 2),
            "speed_mbps": round(mbps, 3),
            "est_180d_seconds": round(est_180d_sec, 1),
        }
    except Exception as exc:
        return {
            "feasible": False,
            "reason": f"Archive probe failed for {probe_date}: {exc}",
        }


def fetch_agg_trades_range(
    session: requests.Session,
    start_id: int,
    target_end_id: int,
    max_workers: int = AGG_WORKERS,
) -> tuple[list[dict[str, Any]], int, str]:
    """Fetch aggTrades from start_id through latest using parallel fromId chunks + tail catch-up."""
    if target_end_id < start_id:
        return [], 0, BINANCE_BASE_URLS[0]

    chunk_starts = list(range(start_id, target_end_id + 1, 1000))
    all_trades: list[dict[str, Any]] = []
    used_base_url = BINANCE_BASE_URLS[0]
    wave_size = max(max_workers * 5, 20)
    requests_made = 0

    def fetch_chunk(fid: int) -> tuple[int, list[dict[str, Any]], dict[str, str], str]:
        data, hdrs, base = binance_get_json(
            session,
            "/api/v3/aggTrades",
            {"symbol": "BTCUSDT", "fromId": fid, "limit": 1000},
            timeout=15.0,
        )
        return fid, data, hdrs, base

    for idx in range(0, len(chunk_starts), wave_size):
        wave = chunk_starts[idx : idx + wave_size]
        wave_results: dict[int, list[dict[str, Any]]] = {}
        max_weight_1m = 0

        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            futures = {pool.submit(fetch_chunk, fid): fid for fid in wave}
            for fut in as_completed(futures):
                fid, data, hdrs, base = fut.result()
                used_base_url = base
                wave_results[fid] = data
                requests_made += 1
                w = hdrs.get("x-mbx-used-weight-1m") or hdrs.get("X-MBX-USED-WEIGHT-1M")
                if w and str(w).isdigit():
                    max_weight_1m = max(max_weight_1m, int(w))

        for fid in wave:
            all_trades.extend(wave_results.get(fid, []))

        if max_weight_1m >= 4500 and (idx + wave_size) < len(chunk_starts):
            time.sleep(15.0)

    # Sequential tail catch-up to avoid dropping trades arriving while waves ran
    max_seen_id = max((int(t["a"]) for t in all_trades), default=start_id - 1)
    while max_seen_id < target_end_id:
        data, _, used_base_url = binance_get_json(
            session,
            "/api/v3/aggTrades",
            {"symbol": "BTCUSDT", "fromId": max_seen_id + 1, "limit": 1000},
            timeout=15.0,
        )
        requests_made += 1
        if not data:
            break
        all_trades.extend(data)
        new_max = max(int(t["a"]) for t in data)
        if new_max <= max_seen_id or len(data) < 1000:
            break
        max_seen_id = new_max

    return all_trades, requests_made, used_base_url


def measure_agg_throughput(
    session: requests.Session,
    latest_id: int,
) -> float:
    """Measure parallel aggTrades request throughput (requests/sec) with 5 small requests."""
    probe_count = 5
    probe_start = max(1, latest_id - probe_count * 100)
    fids = [probe_start + i * 100 for i in range(probe_count)]
    t0 = time.monotonic()
    with ThreadPoolExecutor(max_workers=min(AGG_WORKERS, probe_count)) as pool:
        futs = [
            pool.submit(
                binance_get_json,
                session,
                "/api/v3/aggTrades",
                {"symbol": "BTCUSDT", "fromId": fid, "limit": 100},
                timeout=10.0,
            )
            for fid in fids
        ]
        for fut in as_completed(futs):
            fut.result()
    dt = max(time.monotonic() - t0, 0.05)
    return probe_count / dt


def select_agg_window_start(
    session: requests.Session,
    now_dt: datetime,
    latest_id: int,
    req_per_sec: float,
) -> tuple[str, int, int]:
    """Select the largest UTC-hour-aligned aggTrades window fitting request & time budgets."""
    current_hour = floor_to_hour(now_dt)
    candidates_hours = [24, 18, 12, 8, 6, 4, 2, 1]
    max_by_time = max(20, int(req_per_sec * DEFAULT_MAX_AGG_SECONDS))
    effective_budget = min(DEFAULT_MAX_AGG_REQUESTS, max_by_time)

    fallback_choice: tuple[str, int, int] | None = None
    for hrs in candidates_hours:
        win_start = current_hour - timedelta(hours=hrs)
        start_ms = int(win_start.timestamp() * 1000)
        end_ms = start_ms + 3_599_999
        raw, _, _ = binance_get_json(
            session,
            "/api/v3/aggTrades",
            {"symbol": "BTCUSDT", "startTime": start_ms, "endTime": end_ms, "limit": 1},
            timeout=12.0,
        )
        if not raw:
            continue
        first_id = int(raw[0]["a"])
        needed_reqs = math.ceil(max(1, latest_id - first_id + 1) / 1000)
        win_iso = win_start.strftime("%Y-%m-%dT%H:%M:%SZ")
        fallback_choice = (win_iso, first_id, needed_reqs)
        if needed_reqs <= effective_budget:
            return win_iso, first_id, needed_reqs

    if fallback_choice is not None:
        return fallback_choice

    # Ultimate fallback: current partial hour only
    start_ms = int(current_hour.timestamp() * 1000)
    raw, _, _ = binance_get_json(
        session,
        "/api/v3/aggTrades",
        {"symbol": "BTCUSDT", "startTime": start_ms, "endTime": start_ms + 3_599_999, "limit": 1},
        timeout=12.0,
    )
    first_id = int(raw[0]["a"]) if raw else latest_id
    return (
        current_hour.strftime("%Y-%m-%dT%H:%M:%SZ"),
        first_id,
        math.ceil(max(1, latest_id - first_id + 1) / 1000),
    )


def update_cvd(
    session: requests.Session,
    existing_cvd: dict[str, Any] | None,
    daily_klines: list[dict[str, Any]],
    daily_taker_map: dict[str, dict[str, float]],
    hourly_klines: list[dict[str, Any]],
    hourly_taker_map: dict[str, dict[str, float]],
    now_dt: datetime,
    hourly_cutoff_iso: str,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Update Spot CVD combining 180d baseline and incremental aggTrades precision."""
    existing_state = (existing_cvd or {}).get("state") or {}
    existing_daily = {
        r["date"]: r for r in ((existing_cvd or {}).get("daily") or []) if r.get("date")
    }
    existing_hourly = {
        r["timestamp"]: r for r in ((existing_cvd or {}).get("hourly") or []) if r.get("timestamp")
    }

    last_agg_id: int | None = existing_state.get("last_agg_trade_id")
    last_agg_time_ms: int | None = existing_state.get("last_agg_trade_time_ms")
    agg_window_start_utc: str | None = existing_state.get("agg_window_start_utc")
    total_agg_processed: int = int(existing_state.get("total_agg_trades_processed") or 0)

    # 1. Historical 180d backfill strategy metadata
    yesterday_str = (floor_to_day(now_dt) - timedelta(days=1)).strftime("%Y-%m-%d")
    if existing_state.get("historical_source"):
        hist_source = existing_state["historical_source"]
        hist_reason = existing_state.get("historical_fallback_reason", "")
        archive_probe = existing_state.get("archive_probe")
    else:
        archive_probe = probe_vision_archive_speed(session, yesterday_str)
        # Note: even if feasible, in Phase 1 default budget we only use archive if fast enough;
        # otherwise klines taker_buy_base_asset_volume provides exact matching-engine baseline.
        hist_source = "binance_klines_taker_buy"
        hist_reason = archive_probe.get("reason", "Fallback to Binance kline taker_buy_base_asset_volume")

    # 2. Fetch latest aggTrade to determine incremental range
    latest_raw, _, agg_base_url = binance_get_json(
        session, "/api/v3/aggTrades", {"symbol": "BTCUSDT", "limit": 1}, timeout=12.0
    )
    if not latest_raw:
        raise RuntimeError("Binance aggTrades returned empty latest trade")
    latest_trade = latest_raw[0]
    latest_id = int(latest_trade["a"])
    latest_time_ms = int(latest_trade["T"])

    # Restore previously accumulated aggTrades hourly buckets still inside 7d window
    agg_buckets: dict[str, dict[str, Any]] = {}
    for ts_iso, rec in existing_hourly.items():
        if ts_iso >= hourly_cutoff_iso and rec.get("source") == "binance_spot_aggtrades":
            agg_buckets[ts_iso] = {
                "buy_volume_btc": float(rec["buy_volume_btc"]),
                "sell_volume_btc": float(rec["sell_volume_btc"]),
                "net_volume_btc": float(rec["net_volume_btc"]),
                "trade_count": int(rec.get("trade_count") or 0),
            }

    newly_fetched_count = 0
    requests_made = 0
    resync_note: str | None = None

    if last_agg_id is None or agg_window_start_utc is None:
        req_per_sec = measure_agg_throughput(session, latest_id)
        agg_window_start_utc, start_id, needed_reqs = select_agg_window_start(
            session, now_dt, latest_id, req_per_sec
        )
        trades, requests_made, agg_base_url = fetch_agg_trades_range(session, start_id, latest_id)
        new_buckets, new_max_id, new_max_ms, newly_fetched_count = aggregate_agg_trades(
            trades, start_id - 1
        )
        for h_iso, b in new_buckets.items():
            agg_buckets[h_iso] = b
        if new_max_id is not None:
            last_agg_id = new_max_id
            last_agg_time_ms = new_max_ms or latest_time_ms
        total_agg_processed += newly_fetched_count
        resync_note = (
            f"Initial aggTrades window {agg_window_start_utc}..now "
            f"(~{req_per_sec:.1f} req/s, {needed_reqs} est. chunks)"
        )
    elif latest_id > last_agg_id:
        gap_reqs = math.ceil((latest_id - last_agg_id) / 1000)
        if gap_reqs <= DEFAULT_MAX_AGG_REQUESTS:
            trades, requests_made, agg_base_url = fetch_agg_trades_range(
                session, last_agg_id + 1, latest_id
            )
            new_buckets, new_max_id, new_max_ms, newly_fetched_count = aggregate_agg_trades(
                trades, last_agg_id
            )
            for h_iso, b in new_buckets.items():
                cur = agg_buckets.setdefault(
                    h_iso,
                    {
                        "buy_volume_btc": 0.0,
                        "sell_volume_btc": 0.0,
                        "net_volume_btc": 0.0,
                        "trade_count": 0,
                    },
                )
                cur["buy_volume_btc"] += b["buy_volume_btc"]
                cur["sell_volume_btc"] += b["sell_volume_btc"]
                cur["net_volume_btc"] += b["net_volume_btc"]
                cur["trade_count"] += b["trade_count"]
            if new_max_id is not None:
                last_agg_id = new_max_id
                last_agg_time_ms = new_max_ms or latest_time_ms
            total_agg_processed += newly_fetched_count
        else:
            req_per_sec = measure_agg_throughput(session, latest_id)
            agg_window_start_utc, start_id, needed_reqs = select_agg_window_start(
                session, now_dt, latest_id, req_per_sec
            )
            # Drop stale agg buckets prior to new resync boundary so klines fill the gap
            agg_buckets = {k: v for k, v in agg_buckets.items() if k >= agg_window_start_utc}
            trades, requests_made, agg_base_url = fetch_agg_trades_range(
                session, start_id, latest_id
            )
            new_buckets, new_max_id, new_max_ms, newly_fetched_count = aggregate_agg_trades(
                trades, start_id - 1
            )
            for h_iso, b in new_buckets.items():
                agg_buckets[h_iso] = b
            if new_max_id is not None:
                last_agg_id = new_max_id
                last_agg_time_ms = new_max_ms or latest_time_ms
            total_agg_processed += newly_fetched_count
            resync_note = (
                f"Gap ({gap_reqs} reqs) exceeded budget ({DEFAULT_MAX_AGG_REQUESTS}); "
                f"intermediate hours filled via 1h klines, aggTrades resynced from {agg_window_start_utc}"
            )

    if agg_window_start_utc < hourly_cutoff_iso:
        agg_window_start_utc = hourly_cutoff_iso

    # 3. Build 7-day hourly CVD records (strictly single-source per hour)
    hourly_kline_ts = {r["timestamp"]: r["date"] for r in hourly_klines}
    all_hour_ts = sorted(
        {ts for ts in hourly_kline_ts if ts >= hourly_cutoff_iso}
        | {ts for ts in agg_buckets if ts >= hourly_cutoff_iso}
    )

    hourly_records_raw: list[dict[str, Any]] = []
    for ts_iso in all_hour_ts:
        date_str = hourly_kline_ts.get(ts_iso) or ts_iso[:10]
        if ts_iso >= agg_window_start_utc and ts_iso in agg_buckets:
            b = agg_buckets[ts_iso]
            hourly_records_raw.append(
                {
                    "timestamp": ts_iso,
                    "date": date_str,
                    "buy_volume_btc": b["buy_volume_btc"],
                    "sell_volume_btc": b["sell_volume_btc"],
                    "net_volume_btc": b["net_volume_btc"],
                    "trade_count": b["trade_count"],
                    "source": "binance_spot_aggtrades",
                }
            )
        elif ts_iso >= agg_window_start_utc and ts_iso not in agg_buckets:
            # Hour inside agg window with 0 trades recorded
            if last_agg_time_ms is not None and ts_iso <= ms_to_hour_iso(last_agg_time_ms):
                hourly_records_raw.append(
                    {
                        "timestamp": ts_iso,
                        "date": date_str,
                        "buy_volume_btc": 0.0,
                        "sell_volume_btc": 0.0,
                        "net_volume_btc": 0.0,
                        "trade_count": 0,
                        "source": "binance_spot_aggtrades",
                    }
                )
        else:
            kt = hourly_taker_map.get(ts_iso)
            if kt is None:
                continue
            hourly_records_raw.append(
                {
                    "timestamp": ts_iso,
                    "date": date_str,
                    "buy_volume_btc": kt["taker_buy_btc"],
                    "sell_volume_btc": kt["taker_sell_btc"],
                    "net_volume_btc": kt["net_btc"],
                    "trade_count": None,
                    "source": "binance_klines_taker_buy",
                }
            )

    # Populate hourly trade_count for kline-sourced hours from hourly_klines
    kline_trades_by_ts = {r["timestamp"]: r["trades"] for r in hourly_klines}
    for hr in hourly_records_raw:
        if hr["trade_count"] is None:
            hr["trade_count"] = kline_trades_by_ts.get(hr["timestamp"])

    # 4. Build daily CVD records from baseline forward
    hourly_cutoff_date = hourly_cutoff_iso[:10]
    hours_by_date: dict[str, list[dict[str, Any]]] = {}
    for hr in hourly_records_raw:
        hours_by_date.setdefault(hr["date"], []).append(hr)

    daily_kline_dates = {r["date"] for r in daily_klines}
    all_daily_dates = sorted(
        set(existing_daily.keys()) | daily_kline_dates | set(hours_by_date.keys())
    )

    daily_records: list[dict[str, Any]] = []
    running_cum = 0.0

    for d in all_daily_dates:
        if d < hourly_cutoff_date:
            prev = existing_daily.get(d)
            if prev and prev.get("source") in (
                "binance_spot_aggtrades",
                "mixed_klines_and_aggtrades",
            ):
                buy_v = float(prev["buy_volume_btc"])
                sell_v = float(prev["sell_volume_btc"])
                net_v = float(prev["net_volume_btc"])
                src = prev["source"]
            elif d in daily_taker_map:
                dt = daily_taker_map[d]
                buy_v = dt["taker_buy_btc"]
                sell_v = dt["taker_sell_btc"]
                net_v = dt["net_btc"]
                src = "binance_klines_taker_buy"
            elif prev:
                buy_v = float(prev["buy_volume_btc"])
                sell_v = float(prev["sell_volume_btc"])
                net_v = float(prev["net_volume_btc"])
                src = prev.get("source", "binance_klines_taker_buy")
            else:
                continue
        elif d in hours_by_date:
            hrs = hours_by_date[d]
            buy_v = sum(h["buy_volume_btc"] for h in hrs)
            sell_v = sum(h["sell_volume_btc"] for h in hrs)
            net_v = sum(h["net_volume_btc"] for h in hrs)
            sources_used = {h["source"] for h in hrs}
            if sources_used == {"binance_spot_aggtrades"}:
                src = "binance_spot_aggtrades"
            elif sources_used == {"binance_klines_taker_buy"}:
                src = "binance_klines_taker_buy"
            else:
                src = "mixed_klines_and_aggtrades"
        elif d in daily_taker_map:
            dt = daily_taker_map[d]
            buy_v = dt["taker_buy_btc"]
            sell_v = dt["taker_sell_btc"]
            net_v = dt["net_btc"]
            src = "binance_klines_taker_buy"
        else:
            continue

        running_cum += net_v
        daily_records.append(
            {
                "date": d,
                "buy_volume_btc": round(buy_v, 8),
                "sell_volume_btc": round(sell_v, 8),
                "net_volume_btc": round(net_v, 8),
                "cumulative_cvd_btc": round(running_cum, 8),
                "source": src,
            }
        )

    # 5. Anchor hourly cumulative CVD strictly to the day immediately before hourly_cutoff_date
    anchor_cum = 0.0
    for dr in daily_records:
        if dr["date"] < hourly_cutoff_date:
            anchor_cum = dr["cumulative_cvd_btc"]
        else:
            break

    hourly_running = anchor_cum
    hourly_records: list[dict[str, Any]] = []
    for hr in hourly_records_raw:
        hourly_running += hr["net_volume_btc"]
        hourly_records.append(
            {
                "timestamp": hr["timestamp"],
                "date": hr["date"],
                "buy_volume_btc": round(hr["buy_volume_btc"], 8),
                "sell_volume_btc": round(hr["sell_volume_btc"], 8),
                "net_volume_btc": round(hr["net_volume_btc"], 8),
                "cumulative_cvd_btc": round(hourly_running, 8),
                "trade_count": hr["trade_count"],
                "source": hr["source"],
            }
        )

    baseline_date = daily_records[0]["date"] if daily_records else None
    hist_dates = [dr["date"] for dr in daily_records if dr["source"] == "binance_klines_taker_buy"]
    agg_dates = [
        dr["date"]
        for dr in daily_records
        if dr["source"] in ("binance_spot_aggtrades", "mixed_klines_and_aggtrades")
    ]

    cvd_payload = {
        "unit": "BTC",
        "trade_direction_rule": "m=false -> active buy (+qty); m=true -> active sell (-qty)",
        "state": {
            "baseline_date": baseline_date,
            "historical_source": hist_source,
            "historical_fallback_reason": hist_reason,
            "archive_probe": archive_probe,
            "agg_window_start_utc": agg_window_start_utc,
            "last_agg_trade_id": last_agg_id,
            "last_agg_trade_time_ms": last_agg_time_ms,
            "last_agg_trade_time_utc": (
                ms_to_iso_utc(last_agg_time_ms) if last_agg_time_ms is not None else None
            ),
            "total_agg_trades_processed": total_agg_processed,
        },
        "daily": daily_records,
        "hourly": hourly_records,
    }

    cvd_meta = {
        "status": "ok",
        "error": None,
        "endpoint": f"{agg_base_url}/api/v3/aggTrades + /api/v3/klines",
        "historical_source": hist_source,
        "historical_fallback_reason": hist_reason,
        "historical_coverage_dates": (
            [hist_dates[0], hist_dates[-1]] if hist_dates else None
        ),
        "aggtrades_coverage_dates": [agg_dates[0], agg_dates[-1]] if agg_dates else None,
        "agg_window_start_utc": agg_window_start_utc,
        "last_agg_trade_id": last_agg_id,
        "newly_fetched_agg_trades": newly_fetched_count,
        "agg_requests_made": requests_made,
        "resync_note": resync_note,
        "daily_count": len(daily_records),
        "hourly_count": len(hourly_records),
    }
    return cvd_payload, cvd_meta


def fetch_etf_flows(
    session: requests.Session,
    existing_etf: dict[str, Any] | None,
    cutoff_date: str,
    fetched_at_utc: str,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Fetch BTC Spot ETF daily flows from TFTC JSON with per-fund breakdown."""
    resp = request_with_retry(session, "GET", TFTC_ETF_URL, timeout=20.0)
    payload = resp.json()
    if not isinstance(payload, dict) or not isinstance(payload.get("days"), list):
        raise ValueError("Unexpected TFTC ETF JSON structure: missing 'days' list")

    incoming_records: list[dict[str, Any]] = []
    all_tickers: set[str] = set()

    for item in payload["days"]:
        date_str = item.get("date")
        if not date_str:
            continue
        raw_per_etf = item.get("perEtfUsd")
        per_etf_clean: dict[str, float | None] = {}
        if isinstance(raw_per_etf, dict):
            for ticker, val in sorted(raw_per_etf.items()):
                all_tickers.add(ticker)
                per_etf_clean[ticker] = to_float_or_none(val)

        incoming_records.append(
            {
                "date": str(date_str),
                "total_net_flow_usd": to_float_or_none(item.get("netFlowUsd")),
                "vendor_net_flow_usd": to_float_or_none(item.get("vendorNetFlowUsd")),
                "total_net_assets_usd": to_float_or_none(item.get("totalNetAssetsUsd")),
                "btc_close_usd": to_float_or_none(item.get("btcCloseUsd")),
                "per_etf_usd": per_etf_clean,
            }
        )

    existing_daily = (existing_etf or {}).get("daily") or []
    merged_daily = merge_dedup_records(existing_daily, incoming_records, "date", min_key=cutoff_date)

    etf_payload = {
        "source": payload.get("attribution") or "The Commoner Bitcoin ETF Tracker by TFTC",
        "source_url": TFTC_ETF_URL,
        "underlying_sources": payload.get("sources"),
        "units": payload.get("units") or "USD",
        "updated_through": payload.get("updatedThrough"),
        "source_date_modified": payload.get("dateModified"),
        "fetched_at_utc": fetched_at_utc,
        "etf_tickers": sorted(all_tickers),
        "daily": merged_daily,
    }
    etf_meta = {
        "status": "ok",
        "error": None,
        "endpoint": TFTC_ETF_URL,
        "updated_through": payload.get("updatedThrough"),
        "source_date_modified": payload.get("dateModified"),
        "daily_count": len(merged_daily),
        "date_range": (
            [merged_daily[0]["date"], merged_daily[-1]["date"]] if merged_daily else None
        ),
    }
    return etf_payload, etf_meta


def load_existing_data(path: Path) -> dict[str, Any]:
    """Load existing data.json if present and valid, else return empty dict."""
    if not path.exists():
        return {}
    try:
        with path.open("r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except Exception as exc:
        print(f"[WARN] Failed to load existing {path}: {exc}")
        return {}


def save_json_atomic(path: Path, data: dict[str, Any]) -> int:
    """Atomically write JSON (strictly forbidding NaN/Infinity) and return byte size."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(".json.tmp")
    with tmp_path.open("w", encoding="utf-8", newline="\n") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=2, allow_nan=False)
        fh.write("\n")
    os.replace(tmp_path, path)
    return path.stat().st_size


def run_pipeline(
    data_path: Path = DATA_PATH,
    *,
    binance_fetcher: Callable[..., Any] | None = None,
    coinbase_fetcher: Callable[..., Any] | None = None,
    etf_fetcher: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Execute one full fault-tolerant collection cycle and persist data.json."""
    now_dt = utc_now()
    fetched_at_utc = now_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    today_floor = floor_to_day(now_dt)

    daily_cutoff_dt = today_floor - timedelta(days=DAILY_LOOKBACK_DAYS)
    daily_cutoff_str = daily_cutoff_dt.strftime("%Y-%m-%d")
    daily_cutoff_ms = int(daily_cutoff_dt.timestamp() * 1000)

    cvd_daily_cutoff_dt = today_floor - timedelta(days=CVD_DAILY_LOOKBACK_DAYS)
    cvd_daily_cutoff_ms = int(cvd_daily_cutoff_dt.timestamp() * 1000)

    hourly_cutoff_dt = today_floor - timedelta(days=HOURLY_LOOKBACK_DAYS)
    hourly_cutoff_iso = hourly_cutoff_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    hourly_cutoff_ms = int(hourly_cutoff_dt.timestamp() * 1000)

    existing = load_existing_data(data_path)
    existing_price = existing.get("btc_price") or {}
    existing_bn = existing_price.get("binance") or {}
    existing_cb = existing_price.get("coinbase") or {}
    existing_premium = existing.get("coinbase_premium") or {
        "formula": "(Coinbase BTC-USD - Binance BTC-USDT) / Binance BTC-USDT * 100%",
        "is_approximate_usd_usdt_premium": True,
        "note": COINBASE_PREMIUM_NOTE,
        "daily": [],
        "hourly": [],
    }
    existing_cvd = existing.get("cvd")
    existing_etf = existing.get("etf_flows") or {
        "source": "The Commoner Bitcoin ETF Tracker by TFTC",
        "source_url": TFTC_ETF_URL,
        "units": "USD",
        "updated_through": None,
        "source_date_modified": None,
        "fetched_at_utc": None,
        "etf_tickers": [],
        "daily": [],
    }

    session = build_http_session()
    sources_meta: dict[str, Any] = {}

    # --- 1. Binance BTCUSDT (1d + 1h) ---
    binance_daily = list(existing_bn.get("daily") or [])
    binance_hourly = list(existing_bn.get("hourly") or [])
    cvd_daily_klines: list[dict[str, Any]] = []
    daily_taker_map: dict[str, dict[str, float]] = {}
    hourly_taker_map: dict[str, dict[str, float]] = {}
    binance_ok = False

    try:
        fn_bn = binance_fetcher or fetch_binance_klines
        bn_d_all, daily_taker_map, bn_url = fn_bn(session, "1d", cvd_daily_cutoff_ms)
        cvd_daily_klines = bn_d_all
        bn_d_new = [r for r in bn_d_all if r["date"] >= daily_cutoff_str]
        bn_h_new, hourly_taker_map, _ = fn_bn(session, "1h", hourly_cutoff_ms)
        binance_daily = merge_dedup_records(binance_daily, bn_d_new, "date", min_key=daily_cutoff_str)
        binance_hourly = merge_dedup_records(
            binance_hourly, bn_h_new, "timestamp", min_key=hourly_cutoff_iso
        )
        binance_ok = True
        sources_meta["binance_price"] = {
            "status": "ok",
            "error": None,
            "endpoint": bn_url,
            "daily_count": len(binance_daily),
            "hourly_count": len(binance_hourly),
            "daily_range": (
                [binance_daily[0]["date"], binance_daily[-1]["date"]] if binance_daily else None
            ),
            "hourly_range": (
                [binance_hourly[0]["timestamp"], binance_hourly[-1]["timestamp"]]
                if binance_hourly
                else None
            ),
        }
    except Exception as exc:
        sources_meta["binance_price"] = {
            "status": "error",
            "error": str(exc),
            "preserved_previous_data": bool(binance_daily or binance_hourly),
            "daily_count": len(binance_daily),
            "hourly_count": len(binance_hourly),
        }

    # --- 2. Coinbase BTC-USD (1d + 1h) ---
    coinbase_daily = list(existing_cb.get("daily") or [])
    coinbase_hourly = list(existing_cb.get("hourly") or [])
    coinbase_ok = False

    try:
        fn_cb = coinbase_fetcher or fetch_coinbase_candles
        cb_d_new = fn_cb(session, 86400, daily_cutoff_dt, now_dt)
        cb_h_new = fn_cb(session, 3600, hourly_cutoff_dt, now_dt)
        coinbase_daily = merge_dedup_records(
            coinbase_daily, cb_d_new, "date", min_key=daily_cutoff_str
        )
        coinbase_hourly = merge_dedup_records(
            coinbase_hourly, cb_h_new, "timestamp", min_key=hourly_cutoff_iso
        )
        coinbase_ok = True
        sources_meta["coinbase_price"] = {
            "status": "ok",
            "error": None,
            "endpoint": COINBASE_CANDLES_URL,
            "daily_count": len(coinbase_daily),
            "hourly_count": len(coinbase_hourly),
            "daily_range": (
                [coinbase_daily[0]["date"], coinbase_daily[-1]["date"]] if coinbase_daily else None
            ),
            "hourly_range": (
                [coinbase_hourly[0]["timestamp"], coinbase_hourly[-1]["timestamp"]]
                if coinbase_hourly
                else None
            ),
        }
    except Exception as exc:
        sources_meta["coinbase_price"] = {
            "status": "error",
            "error": str(exc),
            "preserved_previous_data": bool(coinbase_daily or coinbase_hourly),
            "daily_count": len(coinbase_daily),
            "hourly_count": len(coinbase_hourly),
        }

    # --- 3. Coinbase Premium ---
    realtime_snapshot: dict[str, Any] | None = None
    if binance_fetcher is None and coinbase_fetcher is None:
        try:
            realtime_snapshot = fetch_realtime_ticker_snapshot(session)
        except Exception as exc:
            realtime_snapshot = {
                "fetched_at_utc": fetched_at_utc,
                "status": "error",
                "errors": [str(exc)],
                "binance_price": None,
                "coinbase_price": None,
                "binance_ts": None,
                "coinbase_ts": None,
                "ts_diff_sec": None,
                "premium_usd": None,
                "premium_pct": None,
                "is_anomaly": False,
                "missing_reason": "fetch_error",
            }

    if binance_ok or coinbase_ok or not existing_premium.get("daily"):
        fallback_captured_utc = (existing.get("metadata") or {}).get("generated_at_utc")
        coinbase_premium = compute_coinbase_premium(
            binance_daily,
            coinbase_daily,
            binance_hourly,
            coinbase_hourly,
            realtime_snapshot=realtime_snapshot,
            now_dt=now_dt,
            fallback_captured_utc=fallback_captured_utc,
        )
        anomaly_daily = sum(1 for r in coinbase_premium["daily"] if r.get("is_anomaly"))
        anomaly_hourly = sum(1 for r in coinbase_premium["hourly"] if r.get("is_anomaly"))
        mismatch_daily = sum(
            1 for r in coinbase_premium["daily"] if r.get("missing_reason") == "timestamp_mismatch"
        )
        mismatch_hourly = sum(
            1 for r in coinbase_premium["hourly"] if r.get("missing_reason") == "timestamp_mismatch"
        )
        sources_meta["coinbase_premium"] = {
            "status": "ok" if (binance_ok and coinbase_ok) else "partial",
            "error": None if (binance_ok and coinbase_ok) else "Computed with partial/cached price data",
            "daily_count": len(coinbase_premium["daily"]),
            "hourly_count": len(coinbase_premium["hourly"]),
            "anomaly_count": anomaly_daily + anomaly_hourly,
            "timestamp_mismatch_count": mismatch_daily + mismatch_hourly,
            "realtime_snapshot_status": (
                realtime_snapshot.get("status") if realtime_snapshot else "skipped"
            ),
        }
    else:
        coinbase_premium = existing_premium
        sources_meta["coinbase_premium"] = {
            "status": "preserved",
            "error": "Both price sources failed; preserved previous premium data",
            "daily_count": len(coinbase_premium.get("daily") or []),
            "hourly_count": len(coinbase_premium.get("hourly") or []),
        }

    # --- 4. Spot CVD ---
    try:
        if not binance_ok:
            raise RuntimeError("Skipped CVD update because Binance klines failed")
        cvd_payload, cvd_meta = update_cvd(
            session=session,
            existing_cvd=existing_cvd,
            daily_klines=cvd_daily_klines or binance_daily,
            daily_taker_map=daily_taker_map,
            hourly_klines=binance_hourly,
            hourly_taker_map=hourly_taker_map,
            now_dt=now_dt,
            hourly_cutoff_iso=hourly_cutoff_iso,
        )
        sources_meta["cvd"] = cvd_meta
    except Exception as exc:
        cvd_payload = existing_cvd or {
            "unit": "BTC",
            "trade_direction_rule": "m=false -> active buy (+qty); m=true -> active sell (-qty)",
            "state": {},
            "daily": [],
            "hourly": [],
        }
        sources_meta["cvd"] = {
            "status": "error",
            "error": str(exc),
            "preserved_previous_data": bool(existing_cvd),
            "daily_count": len(cvd_payload.get("daily") or []),
            "hourly_count": len(cvd_payload.get("hourly") or []),
        }

    # --- 5. BTC Spot ETF Net Flows ---
    try:
        fn_etf = etf_fetcher or fetch_etf_flows
        etf_payload, etf_meta = fn_etf(session, existing_etf, daily_cutoff_str, fetched_at_utc)
        sources_meta["etf_flows"] = etf_meta
    except Exception as exc:
        etf_payload = existing_etf
        sources_meta["etf_flows"] = {
            "status": "error",
            "error": str(exc),
            "preserved_previous_data": bool(existing_etf.get("daily")),
            "daily_count": len(etf_payload.get("daily") or []),
        }

    statuses = [v.get("status") for v in sources_meta.values()]
    overall_status = "ok" if all(s == "ok" for s in statuses) else "partial_or_error"

    output = {
        "metadata": {
            "project": "btc-monitor",
            "schema_version": "1.0",
            "generated_at_utc": fetched_at_utc,
            "overall_status": overall_status,
            "daily_lookback_days": DAILY_LOOKBACK_DAYS,
            "cvd_daily_lookback_days": CVD_DAILY_LOOKBACK_DAYS,
            "hourly_lookback_days": HOURLY_LOOKBACK_DAYS,
            "missing_value_policy": "null (never substituted with 0)",
            "sources": sources_meta,
        },
        "btc_price": {
            "binance": {
                "symbol": "BTCUSDT",
                "quote": "USDT",
                "daily": binance_daily,
                "hourly": binance_hourly,
            },
            "coinbase": {
                "symbol": "BTC-USD",
                "quote": "USD",
                "daily": coinbase_daily,
                "hourly": coinbase_hourly,
            },
        },
        "coinbase_premium": coinbase_premium,
        "cvd": cvd_payload,
        "etf_flows": etf_payload,
    }

    byte_size = save_json_atomic(data_path, output)
    output["metadata"]["output_bytes"] = byte_size
    return output


def main() -> None:
    """CLI entry point."""
    result = run_pipeline(DATA_PATH)
    meta = result["metadata"]
    print(f"[BTC-Monitor] generated_at_utc={meta['generated_at_utc']} status={meta['overall_status']}")
    print(f"[BTC-Monitor] output={DATA_PATH} size={meta.get('output_bytes', 0) / 1024:.1f} KB")
    for name, info in meta["sources"].items():
        print(f"  - {name}: status={info.get('status')} details={json.dumps(info, ensure_ascii=False)}")


if __name__ == "__main__":
    main()
