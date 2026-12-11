"""Independent multi-exchange BTC derivatives (Price, OI, Volume, Long Liquidations) collector.

Collects 1-hour aligned BTC derivatives data across public, zero-key REST APIs:
- OKX (USD-M & Coin-M swaps/futures combined OI & volume, swap 1h price, filled long liquidations)
- Gate.io (BTC_USDT & BTC_USD open interest, contract volume, long liquidations)
- Deribit (BTC futures live OI snapshot + 30d 1h volume via TradingView chart data)
- Binance & Bybit (adaptive; fail-fast on HTTP 403/451 geo-restriction, aggregated if reachable)

Writes deduplicated hourly records (retaining up to 60 days) to data/derivatives.json.
Preserves prior valid records on upstream errors; never fabricates data or replaces missing fields with 0.
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import sys
import time
from typing import Any

import requests

ROOT_DIR = Path(__file__).resolve().parent.parent
OUTPUT_PATH = ROOT_DIR / "data" / "derivatives.json"

REQUEST_TIMEOUT_SEC = float(os.getenv("DERIVATIVES_TIMEOUT_SEC", "15"))
MAX_RETRIES = int(os.getenv("DERIVATIVES_MAX_RETRIES", "3"))
LOOKBACK_DAYS = int(os.getenv("DERIVATIVES_LOOKBACK_DAYS", "30"))
RETENTION_HOURS = int(os.getenv("DERIVATIVES_RETENTION_HOURS", str(60 * 24)))
MAX_LIQ_PAGES = int(os.getenv("DERIVATIVES_MAX_LIQ_PAGES", "15"))
MAX_DERIBIT_INSTRUMENTS = int(os.getenv("DERIVATIVES_MAX_DERIBIT_INSTRUMENTS", "4"))

HEADERS = {
    "User-Agent": "btc-monitor-derivatives/1.0 (+https://github.com/fabaoin/btc-monitor)",
    "Accept": "application/json",
}

GEO_RESTRICTED_CODES = {403, 451}
RETRYABLE_CODES = {429, 500, 502, 503, 504}


class GeoRestrictedError(RuntimeError):
    """Raised when an exchange returns HTTP 403 or 451."""

    def __init__(self, status_code: int, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code


class UpstreamRequestError(RuntimeError):
    """Raised when an upstream request fails after retries."""

    def __init__(self, message: str, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


def utc_now_iso() -> str:
    """Return current UTC ISO-8601 timestamp."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def hour_floor_s(ts_seconds: float | int) -> int:
    """Floor epoch seconds to exact UTC hour boundary."""
    return (int(ts_seconds) // 3600) * 3600


def ts_to_iso(ts_seconds: int) -> str:
    """Format epoch seconds as UTC ISO-8601 hour string."""
    return datetime.fromtimestamp(ts_seconds, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def safe_float(val: Any) -> float | None:
    """Convert value to finite float, returning None for invalid/non-finite inputs."""
    if val is None or isinstance(val, bool):
        return None
    try:
        num = float(val)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(num):
        return None
    return num


def round_opt(val: float | None, digits: int = 2) -> float | None:
    """Round finite float cleanly, preserving None."""
    if val is None or not math.isfinite(val):
        return None
    return round(val, digits)


def http_get_json(
    session: requests.Session,
    url: str,
    params: dict[str, Any] | None = None,
    timeout: float = REQUEST_TIMEOUT_SEC,
    max_retries: int = MAX_RETRIES,
) -> Any:
    """Perform GET with timeout, exponential backoff on 429/5xx, and fail-fast on 403/451."""
    last_exc: Exception | None = None
    for attempt in range(max_retries):
        try:
            resp = session.get(url, params=params, headers=HEADERS, timeout=timeout)
        except (requests.Timeout, requests.ConnectionError, requests.RequestException) as exc:
            last_exc = UpstreamRequestError(f"{type(exc).__name__}: {str(exc)[:180]}")
            if attempt + 1 < max_retries:
                time.sleep(min(8.0, 1.0 * (2 ** attempt)))
                continue
            raise last_exc from exc

        if resp.status_code in GEO_RESTRICTED_CODES:
            raise GeoRestrictedError(resp.status_code, f"HTTP {resp.status_code} geo/edge blocked")

        if resp.status_code in RETRYABLE_CODES:
            last_exc = UpstreamRequestError(
                f"HTTP {resp.status_code}: {resp.text[:160]}",
                status_code=resp.status_code,
            )
            if attempt + 1 < max_retries:
                retry_after = safe_float(resp.headers.get("Retry-After"))
                delay = min(10.0, retry_after if retry_after and retry_after > 0 else 1.2 * (2 ** attempt))
                time.sleep(delay)
                continue
            raise last_exc

        if resp.status_code != 200:
            raise UpstreamRequestError(
                f"HTTP {resp.status_code}: {resp.text[:180]}",
                status_code=resp.status_code,
            )

        try:
            return resp.json()
        except ValueError as exc:
            raise UpstreamRequestError(f"Invalid JSON from {url}: {exc}") from exc

    raise last_exc or UpstreamRequestError(f"Exhausted retries for {url}")


# ---------------------------------------------------------------------------
# Exchange collectors
# ---------------------------------------------------------------------------


def collect_okx(session: requests.Session, now_s: int) -> dict[str, Any]:
    """Collect 30d 1h OI/Volume, 1h Swap price, and filled Long Liquidations from OKX."""
    begin_ms = (now_s - (LOOKBACK_DAYS + 1) * 86400) * 1000
    end_ms = now_s * 1000
    hourly: dict[int, dict[str, Any]] = {}
    errors: list[str] = []
    endpoints = {
        "oi_volume": "https://www.okx.com/api/v5/rubik/stat/contracts/open-interest-volume",
        "price": "https://www.okx.com/api/v5/market/history-candles",
        "liquidations": "https://www.okx.com/api/v5/public/liquidation-orders",
    }

    # 1. Combined BTC contracts (futures + swaps, USDT & USD) OI and Volume (1H)
    oiv_ok = False
    try:
        oiv_payload = http_get_json(
            session,
            endpoints["oi_volume"],
            params={"ccy": "BTC", "period": "1H", "begin": str(begin_ms), "end": str(end_ms)},
        )
        if str(oiv_payload.get("code")) != "0":
            raise UpstreamRequestError(f"OKX OI&Vol error code={oiv_payload.get('code')} msg={oiv_payload.get('msg')}")
        for row in oiv_payload.get("data", []):
            if not isinstance(row, list) or len(row) < 3:
                continue
            ts_ms = safe_float(row[0])
            oi_usd = safe_float(row[1])
            vol_usd = safe_float(row[2])
            if ts_ms is None:
                continue
            ts = hour_floor_s(ts_ms / 1000.0)
            entry = hourly.setdefault(ts, {})
            if oi_usd is not None and oi_usd >= 0:
                entry["oi_usd"] = round(oi_usd, 2)
            if vol_usd is not None and vol_usd >= 0:
                entry["volume_usd"] = round(vol_usd, 2)
        oiv_ok = len(hourly) > 0
    except Exception as exc:
        errors.append(f"oi_volume: {exc}")

    # 2. BTC-USDT-SWAP 1H close price (market/candles + history-candles up to 31 days)
    price_ok = False
    try:
        target_min_ms = (now_s - (LOOKBACK_DAYS + 1) * 86400) * 1000
        seen_ts: set[int] = set()

        def consume_candles(rows: list[Any]) -> int | None:
            min_ms: int | None = None
            for row in rows:
                if not isinstance(row, list) or len(row) < 5:
                    continue
                t_ms = safe_float(row[0])
                close_px = safe_float(row[4])
                if t_ms is None or close_px is None or close_px <= 0:
                    continue
                t_int = int(t_ms)
                if min_ms is None or t_int < min_ms:
                    min_ms = t_int
                ts = hour_floor_s(t_int / 1000.0)
                if ts not in seen_ts:
                    seen_ts.add(ts)
                    hourly.setdefault(ts, {})["price"] = round(close_px, 2)
            return min_ms

        cur_payload = http_get_json(
            session,
            "https://www.okx.com/api/v5/market/candles",
            params={"instId": "BTC-USDT-SWAP", "bar": "1H", "limit": "100"},
        )
        after_ms = consume_candles(cur_payload.get("data", []))
        for _ in range(10):
            if after_ms is None or after_ms <= target_min_ms:
                break
            hist_payload = http_get_json(
                session,
                "https://www.okx.com/api/v5/market/history-candles",
                params={"instId": "BTC-USDT-SWAP", "bar": "1H", "limit": "100", "after": str(after_ms)},
            )
            rows = hist_payload.get("data", [])
            if not rows:
                break
            new_min = consume_candles(rows)
            if new_min is None or new_min >= after_ms:
                break
            after_ms = new_min
        price_ok = len(seen_ts) > 0
    except Exception as exc:
        errors.append(f"price: {exc}")

    # 3. OKX Liquidations: STRICTLY posSide == "long" (or net mode side == "sell")
    # Contract face values verified via /api/v5/public/instruments:
    #   BTC-USDT-SWAP -> ctVal=0.01 BTC (linear -> sz * ctVal * bkPx = USD)
    #   BTC-USD-SWAP  -> ctVal=100 USD  (inverse -> sz * ctVal = USD)
    liq_ok = False
    liq_details_count = 0
    try:
        ct_val_usdt = 0.01
        ct_val_usd = 100.0
        for fam, default_val, is_linear in [("BTC-USDT", 0.01, True), ("BTC-USD", 100.0, False)]:
            try:
                inst_resp = http_get_json(
                    session,
                    "https://www.okx.com/api/v5/public/instruments",
                    params={"instType": "SWAP", "instFamily": fam},
                )
                for item in inst_resp.get("data", []):
                    if item.get("instId") == f"{fam}-SWAP":
                        parsed = safe_float(item.get("ctVal"))
                        if parsed and parsed > 0:
                            if is_linear:
                                ct_val_usdt = parsed
                            else:
                                ct_val_usd = parsed
            except Exception:
                if is_linear:
                    ct_val_usdt = default_val
                else:
                    ct_val_usd = default_val

        liq_buckets: dict[int, float] = {}
        liq_window_start_ms = (now_s - 7 * 86400) * 1000
        seen_liq_keys: set[tuple[str, str, str, str]] = set()

        for fam, is_linear, ct_val in [
            ("BTC-USDT", True, ct_val_usdt),
            ("BTC-USD", False, ct_val_usd),
        ]:
            after_arg: str | None = None
            for _ in range(MAX_LIQ_PAGES):
                params: dict[str, Any] = {
                    "instType": "SWAP",
                    "instFamily": fam,
                    "state": "filled",
                    "limit": "100",
                }
                if after_arg is not None:
                    params["after"] = after_arg
                liq_payload = http_get_json(session, endpoints["liquidations"], params=params)
                if str(liq_payload.get("code")) != "0":
                    break
                blocks = liq_payload.get("data", [])
                if not blocks:
                    break

                batch_min_ts: int | None = None
                batch_details = 0
                for blk in blocks:
                    for det in blk.get("details", []):
                        batch_details += 1
                        ts_ms_f = safe_float(det.get("ts") or det.get("time"))
                        if ts_ms_f is None:
                            continue
                        ts_ms = int(ts_ms_f)
                        if batch_min_ts is None or ts_ms < batch_min_ts:
                            batch_min_ts = ts_ms

                        pos_side = str(det.get("posSide", "")).lower().strip()
                        side = str(det.get("side", "")).lower().strip()
                        # Strictly long liquidations:
                        # Hedge mode marks liquidated long positions with posSide == "long" (and closing side == "sell").
                        # Net mode uses posSide == "net" or "" with side == "sell".
                        is_long_liq = (pos_side == "long") or (pos_side in ("", "net") and side == "sell")
                        if not is_long_liq:
                            continue

                        dedup_key = (
                            fam,
                            str(ts_ms),
                            str(det.get("sz", "")),
                            str(det.get("bkPx", "")),
                        )
                        if dedup_key in seen_liq_keys:
                            continue
                        seen_liq_keys.add(dedup_key)

                        sz = safe_float(det.get("sz"))
                        bk_px = safe_float(det.get("bkPx"))
                        if sz is None or sz <= 0:
                            continue
                        if is_linear:
                            if bk_px is None or bk_px <= 0:
                                continue
                            usd = sz * ct_val * bk_px
                        else:
                            usd = sz * ct_val

                        h_ts = hour_floor_s(ts_ms / 1000.0)
                        liq_buckets[h_ts] = liq_buckets.get(h_ts, 0.0) + usd
                        liq_details_count += 1

                if batch_details == 0 or batch_min_ts is None or batch_min_ts < liq_window_start_ms:
                    break
                next_after = str(batch_min_ts - 1)
                if next_after == after_arg:
                    break
                after_arg = next_after

        for h_ts, liq_usd in liq_buckets.items():
            hourly.setdefault(h_ts, {})["long_liq_usd"] = round(liq_usd, 2)
        liq_ok = True
    except Exception as exc:
        errors.append(f"liquidations: {exc}")

    return {
        "exchange": "okx",
        "status": "ok" if (oiv_ok and not errors) else ("partial" if (oiv_ok or price_ok or liq_ok) else "error"),
        "endpoints": endpoints,
        "hourly": hourly,
        "continuous_oi": oiv_ok,
        "has_volume": oiv_ok,
        "has_price": price_ok,
        "has_long_liq": liq_ok,
        "liq_events_captured": liq_details_count,
        "errors": errors,
    }


def collect_gate(session: requests.Session, now_s: int) -> dict[str, Any]:
    """Collect 30d 1h OI, Volume, and Long Liquidations from Gate.io (USDT + BTC-margined)."""
    start_s = hour_floor_s(now_s - (LOOKBACK_DAYS + 1) * 86400)
    hourly_parts: dict[int, dict[str, float]] = {}
    errors: list[str] = []
    endpoints = {
        "usdt_stats": "https://api.gateio.ws/api/v4/futures/usdt/contract_stats",
        "btc_stats": "https://api.gateio.ws/api/v4/futures/btc/contract_stats",
        "usdt_candles": "https://api.gateio.ws/api/v4/futures/usdt/candlesticks",
        "btc_candles": "https://api.gateio.ws/api/v4/futures/btc/candlesticks",
    }

    def fetch_stats(url: str, contract: str, prefix: str, inverse_fallback: bool) -> int:
        # Gate contract_stats supports `from` and `limit` (max ~200 rows per call)
        rows_count = 0
        cursor_from = start_s
        for _ in range(8):
            data = http_get_json(
                session,
                url,
                params={"contract": contract, "interval": "1h", "from": cursor_from, "limit": 200},
            )
            if not isinstance(data, list) or not data:
                break
            max_t = cursor_from
            new_rows = 0
            for item in data:
                t_raw = safe_float(item.get("time"))
                if t_raw is None:
                    continue
                t_int = hour_floor_s(t_raw)
                if t_int > max_t:
                    max_t = t_int
                bucket = hourly_parts.setdefault(t_int, {})
                oi_usd = safe_float(item.get("open_interest_usd"))
                if oi_usd is None and inverse_fallback:
                    # Gate BTC_USD inverse contract has $1 face value
                    oi_usd = safe_float(item.get("open_interest"))
                if oi_usd is not None and oi_usd >= 0:
                    bucket[f"{prefix}_oi"] = oi_usd
                long_liq = safe_float(item.get("long_liq_usd"))
                if long_liq is None:
                    long_liq = safe_float(item.get("long_liq_usd_new"))
                if long_liq is not None and long_liq >= 0:
                    bucket[f"{prefix}_liq"] = long_liq
                mark_px = safe_float(item.get("mark_price"))
                if mark_px is not None and mark_px > 0 and prefix == "usdt":
                    bucket["price"] = mark_px
                new_rows += 1
                rows_count += 1
            if new_rows < 150 or max_t <= cursor_from or max_t >= now_s - 3600:
                break
            cursor_from = max_t + 3600
        return rows_count

    def fetch_candles(url: str, contract: str, prefix: str, is_usdt: bool) -> int:
        # Gate candlesticks accepts `from` & `to` with <= 1000 points (5-day chunks = 120 points)
        rows_count = 0
        chunk_s = 5 * 86400
        cursor = start_s
        while cursor < now_s:
            chunk_end = min(now_s, cursor + chunk_s)
            data = http_get_json(
                session,
                url,
                params={"contract": contract, "interval": "1h", "from": cursor, "to": chunk_end},
            )
            if isinstance(data, list):
                for bar in data:
                    t_raw = safe_float(bar.get("t"))
                    if t_raw is None:
                        continue
                    t_int = hour_floor_s(t_raw)
                    bucket = hourly_parts.setdefault(t_int, {})
                    if is_usdt:
                        # Gate futures USDT candlesticks `sum` is exact quote volume in USDT
                        vol_usd = safe_float(bar.get("sum"))
                        close_px = safe_float(bar.get("c"))
                        if close_px and close_px > 0 and "price" not in bucket:
                            bucket["price"] = close_px
                    else:
                        # Gate BTC_USD inverse contract: 1 contract = $1 notional
                        vol_usd = safe_float(bar.get("v"))
                    if vol_usd is not None and vol_usd >= 0:
                        bucket[f"{prefix}_vol"] = vol_usd
                        rows_count += 1
            cursor = chunk_end + 3600
        return rows_count

    usdt_stats_n = 0
    btc_stats_n = 0
    usdt_vol_n = 0
    btc_vol_n = 0

    try:
        usdt_stats_n = fetch_stats(endpoints["usdt_stats"], "BTC_USDT", "usdt", inverse_fallback=False)
    except Exception as exc:
        errors.append(f"usdt_stats: {exc}")

    try:
        btc_stats_n = fetch_stats(endpoints["btc_stats"], "BTC_USD", "btc", inverse_fallback=True)
    except Exception as exc:
        errors.append(f"btc_stats: {exc}")

    try:
        usdt_vol_n = fetch_candles(endpoints["usdt_candles"], "BTC_USDT", "usdt", is_usdt=True)
    except Exception as exc:
        errors.append(f"usdt_candles: {exc}")

    try:
        btc_vol_n = fetch_candles(endpoints["btc_candles"], "BTC_USD", "btc", is_usdt=False)
    except Exception as exc:
        errors.append(f"btc_candles: {exc}")

    hourly: dict[int, dict[str, Any]] = {}
    for ts, parts in hourly_parts.items():
        entry: dict[str, Any] = {}
        # OI: sum USDT + BTC-margined when available
        oi_vals = [parts[k] for k in ("usdt_oi", "btc_oi") if k in parts]
        if oi_vals:
            entry["oi_usd"] = round(sum(oi_vals), 2)
        vol_vals = [parts[k] for k in ("usdt_vol", "btc_vol") if k in parts]
        if vol_vals:
            entry["volume_usd"] = round(sum(vol_vals), 2)
        liq_vals = [parts[k] for k in ("usdt_liq", "btc_liq") if k in parts]
        if liq_vals:
            entry["long_liq_usd"] = round(sum(liq_vals), 2)
        if "price" in parts:
            entry["price"] = round(parts["price"], 2)
        if entry:
            hourly[ts] = entry

    has_oi = usdt_stats_n > 0 or btc_stats_n > 0
    has_vol = usdt_vol_n > 0 or btc_vol_n > 0
    return {
        "exchange": "gate",
        "status": "ok" if (has_oi and has_vol and not errors) else ("partial" if (has_oi or has_vol) else "error"),
        "endpoints": endpoints,
        "hourly": hourly,
        "continuous_oi": has_oi,
        "has_volume": has_vol,
        "has_price": usdt_stats_n > 0 or usdt_vol_n > 0,
        "has_long_liq": has_oi,
        "errors": errors,
    }


def collect_deribit(session: requests.Session, now_s: int) -> dict[str, Any]:
    """Collect 30d 1h BTC futures volume and current live BTC futures OI snapshot from Deribit."""
    hourly: dict[int, dict[str, Any]] = {}
    errors: list[str] = []
    endpoints = {
        "book_summary": "https://www.deribit.com/api/v2/public/get_book_summary_by_currency",
        "chart_data": "https://www.deribit.com/api/v2/public/get_tradingview_chart_data",
    }

    current_hour = hour_floor_s(now_s)
    total_oi_usd: float | None = None
    active_instruments: list[tuple[str, float]] = []

    try:
        bs_payload = http_get_json(
            session,
            endpoints["book_summary"],
            params={"currency": "BTC", "kind": "future"},
        )
        summaries = bs_payload.get("result", [])
        if isinstance(summaries, list) and summaries:
            oi_sum = 0.0
            for item in summaries:
                name = str(item.get("instrument_name", ""))
                oi_val = safe_float(item.get("open_interest"))
                vol_usd_24h = safe_float(item.get("volume_usd")) or 0.0
                if oi_val is not None and oi_val >= 0:
                    oi_sum += oi_val
                if name:
                    active_instruments.append((name, vol_usd_24h))
            total_oi_usd = round(oi_sum, 2)
            hourly.setdefault(current_hour, {})["oi_usd"] = total_oi_usd
    except Exception as exc:
        errors.append(f"book_summary: {exc}")

    # Pick BTC-PERPETUAL plus top dated futures by 24h USD volume (bounded by MAX_DERIBIT_INSTRUMENTS)
    selected_instruments = ["BTC-PERPETUAL"]
    for name, vol_24h in sorted(active_instruments, key=lambda x: x[1], reverse=True):
        if name != "BTC-PERPETUAL" and vol_24h > 0:
            selected_instruments.append(name)
        if len(selected_instruments) >= MAX_DERIBIT_INSTRUMENTS:
            break

    start_ms = (now_s - (LOOKBACK_DAYS + 1) * 86400) * 1000
    end_ms = now_s * 1000
    vol_hours = 0

    for inst in selected_instruments:
        try:
            tv = http_get_json(
                session,
                endpoints["chart_data"],
                params={
                    "instrument_name": inst,
                    "start_timestamp": str(start_ms),
                    "end_timestamp": str(end_ms),
                    "resolution": "60",
                },
            )
            res = tv.get("result", {})
            ticks = res.get("ticks", [])
            closes = res.get("close", [])
            vols = res.get("volume", [])
            for idx, tick in enumerate(ticks):
                t_ms = safe_float(tick)
                close_px = safe_float(closes[idx]) if idx < len(closes) else None
                vol_btc = safe_float(vols[idx]) if idx < len(vols) else None
                if t_ms is None or close_px is None or close_px <= 0:
                    continue
                ts = hour_floor_s(t_ms / 1000.0)
                bucket = hourly.setdefault(ts, {})
                if inst == "BTC-PERPETUAL" and "price" not in bucket:
                    bucket["price"] = round(close_px, 2)
                if vol_btc is not None and vol_btc >= 0:
                    bucket["volume_usd"] = round(bucket.get("volume_usd", 0.0) + vol_btc * close_px, 2)
                    vol_hours += 1
        except Exception as exc:
            errors.append(f"chart_{inst}: {exc}")

    return {
        "exchange": "deribit",
        "status": "ok" if (vol_hours > 0 and total_oi_usd is not None and not errors) else (
            "partial" if (vol_hours > 0 or total_oi_usd is not None) else "error"
        ),
        "endpoints": endpoints,
        "hourly": hourly,
        # Deribit does not expose historical hourly OI on its free public endpoint;
        # live OI accumulates cleanly from deployment forward and is stored separately.
        "continuous_oi": False,
        "has_volume": vol_hours > 0,
        "has_price": vol_hours > 0,
        "has_long_liq": False,
        "live_oi_snapshot_usd": total_oi_usd,
        "instruments_sampled": selected_instruments,
        "errors": errors,
    }


def collect_binance(session: requests.Session, now_s: int) -> dict[str, Any]:
    """Attempt Binance USD-M & COIN-M futures APIs; fail-fast on HTTP 451/403."""
    endpoints = {
        "um_oi_hist": "https://fapi.binance.com/futures/data/openInterestHist",
        "um_klines": "https://fapi.binance.com/fapi/v1/klines",
        "um_force_orders": "https://fapi.binance.com/fapi/v1/allForceOrders",
        "cm_oi_hist": "https://dapi.binance.com/futures/data/openInterestHist",
    }
    hourly_parts: dict[int, dict[str, float]] = {}
    errors: list[str] = []

    try:
        # Probe geo-availability with fail-fast (30d OI hist limit=500 -> up to ~21d per call, 2 calls for 30d)
        start_ms = (now_s - (LOOKBACK_DAYS + 1) * 86400) * 1000
        um_oi = http_get_json(
            session,
            endpoints["um_oi_hist"],
            params={"symbol": "BTCUSDT", "period": "1h", "limit": 500},
        )
        if isinstance(um_oi, list):
            for row in um_oi:
                t_ms = safe_float(row.get("timestamp"))
                val = safe_float(row.get("sumOpenInterestValue"))
                if t_ms is not None and val is not None and val >= 0:
                    hourly_parts.setdefault(hour_floor_s(t_ms / 1000.0), {})["um_oi"] = val
            if um_oi:
                earliest = safe_float(um_oi[0].get("timestamp"))
                if earliest and earliest > start_ms:
                    older = http_get_json(
                        session,
                        endpoints["um_oi_hist"],
                        params={"symbol": "BTCUSDT", "period": "1h", "limit": 500, "endTime": int(earliest - 1)},
                    )
                    if isinstance(older, list):
                        for row in older:
                            t_ms = safe_float(row.get("timestamp"))
                            val = safe_float(row.get("sumOpenInterestValue"))
                            if t_ms is not None and val is not None and val >= 0:
                                hourly_parts.setdefault(hour_floor_s(t_ms / 1000.0), {})["um_oi"] = val

        # Binance USD-M Futures Klines for Volume (row[7] quote asset volume USDT) & Price (row[4])
        um_kl = http_get_json(
            session,
            endpoints["um_klines"],
            params={"symbol": "BTCUSDT", "interval": "1h", "limit": 720},
        )
        if isinstance(um_kl, list):
            for bar in um_kl:
                if len(bar) < 8:
                    continue
                t_ms = safe_float(bar[0])
                close_px = safe_float(bar[4])
                vol_usd = safe_float(bar[7])
                if t_ms is None:
                    continue
                bucket = hourly_parts.setdefault(hour_floor_s(t_ms / 1000.0), {})
                if close_px and close_px > 0:
                    bucket["price"] = close_px
                if vol_usd is not None and vol_usd >= 0:
                    bucket["um_vol"] = vol_usd

        # Binance COIN-M OI ($100 per BTCUSD contract -> value in BTC * price or sumOpenInterestValue)
        try:
            cm_oi = http_get_json(
                session,
                endpoints["cm_oi_hist"],
                params={"pair": "BTCUSD", "contractType": "ALL", "period": "1h", "limit": 500},
            )
            if isinstance(cm_oi, list):
                for row in cm_oi:
                    t_ms = safe_float(row.get("timestamp"))
                    contracts = safe_float(row.get("sumOpenInterest"))
                    if t_ms is not None and contracts is not None and contracts >= 0:
                        # Binance BTCUSD coin-margined futures face value is $100 per contract
                        hourly_parts.setdefault(hour_floor_s(t_ms / 1000.0), {})["cm_oi_usd"] = contracts * 100.0
        except Exception as exc:
            errors.append(f"cm_oi: {exc}")

        # Binance USD-M ForceOrders: side == "SELL" is Long Liquidation
        try:
            forces = http_get_json(
                session,
                endpoints["um_force_orders"],
                params={"symbol": "BTCUSDT", "limit": 100},
            )
            if isinstance(forces, list):
                for fo in forces:
                    if str(fo.get("side", "")).upper() != "SELL":
                        continue
                    t_ms = safe_float(fo.get("time"))
                    px = safe_float(fo.get("averagePrice") or fo.get("price"))
                    qty = safe_float(fo.get("executedQty") or fo.get("origQty"))
                    if t_ms is None or px is None or qty is None or px <= 0 or qty <= 0:
                        continue
                    h_ts = hour_floor_s(t_ms / 1000.0)
                    bucket = hourly_parts.setdefault(h_ts, {})
                    bucket["long_liq"] = bucket.get("long_liq", 0.0) + (px * qty)
        except Exception as exc:
            errors.append(f"force_orders: {exc}")
    except GeoRestrictedError as exc:
        return {
            "exchange": "binance",
            "status": "geo_restricted",
            "http_status": exc.status_code,
            "endpoints": endpoints,
            "hourly": {},
            "continuous_oi": False,
            "has_volume": False,
            "has_price": False,
            "has_long_liq": False,
            "errors": [str(exc)],
        }
    except Exception as exc:
        return {
            "exchange": "binance",
            "status": "error",
            "endpoints": endpoints,
            "hourly": {},
            "continuous_oi": False,
            "has_volume": False,
            "has_price": False,
            "has_long_liq": False,
            "errors": [str(exc)],
        }

    hourly: dict[int, dict[str, Any]] = {}
    for ts, p in hourly_parts.items():
        entry: dict[str, Any] = {}
        oi_vals = [p[k] for k in ("um_oi", "cm_oi_usd") if k in p]
        if oi_vals:
            entry["oi_usd"] = round(sum(oi_vals), 2)
        if "um_vol" in p:
            entry["volume_usd"] = round(p["um_vol"], 2)
        if "price" in p:
            entry["price"] = round(p["price"], 2)
        if "long_liq" in p:
            entry["long_liq_usd"] = round(p["long_liq"], 2)
        if entry:
            hourly[ts] = entry

    return {
        "exchange": "binance",
        "status": "ok" if hourly and not errors else ("partial" if hourly else "error"),
        "endpoints": endpoints,
        "hourly": hourly,
        "continuous_oi": len(hourly) > 0,
        "has_volume": any("volume_usd" in v for v in hourly.values()),
        "has_price": any("price" in v for v in hourly.values()),
        "has_long_liq": any("long_liq_usd" in v for v in hourly.values()),
        "errors": errors,
    }


def collect_bybit(session: requests.Session, now_s: int) -> dict[str, Any]:
    """Attempt Bybit V5 public linear/inverse futures APIs; fail-fast on HTTP 403/451."""
    endpoints = {
        "open_interest": "https://api.bybit.com/v5/market/open-interest",
        "kline": "https://api.bybit.com/v5/market/kline",
    }
    hourly_parts: dict[int, dict[str, float]] = {}
    errors: list[str] = []

    try:
        for cat, sym, oi_key, vol_key, is_linear in [
            ("linear", "BTCUSDT", "lin_oi_btc", "lin_vol_usd", True),
            ("inverse", "BTCUSD", "inv_oi_usd", "inv_vol_usd", False),
        ]:
            kl = http_get_json(
                session,
                endpoints["kline"],
                params={"category": cat, "symbol": sym, "interval": "60", "limit": 720},
            )
            for bar in kl.get("result", {}).get("list", []):
                if len(bar) < 7:
                    continue
                t_ms = safe_float(bar[0])
                close_px = safe_float(bar[4])
                # Bybit V5 linear kline bar[6] is turnover in quote currency (USDT); inverse bar[5] is contracts ($1)
                vol_usd = safe_float(bar[6]) if is_linear else safe_float(bar[5])
                if t_ms is None:
                    continue
                bucket = hourly_parts.setdefault(hour_floor_s(t_ms / 1000.0), {})
                if is_linear and close_px and close_px > 0:
                    bucket["price"] = close_px
                if vol_usd is not None and vol_usd >= 0:
                    bucket[vol_key] = vol_usd

            oi = http_get_json(
                session,
                endpoints["open_interest"],
                params={"category": cat, "symbol": sym, "intervalTime": "1h", "limit": 200},
            )
            for row in oi.get("result", {}).get("list", []):
                t_ms = safe_float(row.get("timestamp"))
                val = safe_float(row.get("openInterest"))
                if t_ms is not None and val is not None and val >= 0:
                    hourly_parts.setdefault(hour_floor_s(t_ms / 1000.0), {})[oi_key] = val
    except GeoRestrictedError as exc:
        return {
            "exchange": "bybit",
            "status": "geo_restricted",
            "http_status": exc.status_code,
            "endpoints": endpoints,
            "hourly": {},
            "continuous_oi": False,
            "has_volume": False,
            "has_price": False,
            "has_long_liq": False,
            "errors": [str(exc)],
        }
    except Exception as exc:
        return {
            "exchange": "bybit",
            "status": "error",
            "endpoints": endpoints,
            "hourly": {},
            "continuous_oi": False,
            "has_volume": False,
            "has_price": False,
            "has_long_liq": False,
            "errors": [str(exc)],
        }

    hourly: dict[int, dict[str, Any]] = {}
    for ts, p in hourly_parts.items():
        entry: dict[str, Any] = {}
        px = p.get("price")
        oi_usd = 0.0
        has_oi = False
        if "lin_oi_btc" in p and px and px > 0:
            oi_usd += p["lin_oi_btc"] * px
            has_oi = True
        if "inv_oi_usd" in p:
            oi_usd += p["inv_oi_usd"]
            has_oi = True
        if has_oi:
            entry["oi_usd"] = round(oi_usd, 2)
        vol_vals = [p[k] for k in ("lin_vol_usd", "inv_vol_usd") if k in p]
        if vol_vals:
            entry["volume_usd"] = round(sum(vol_vals), 2)
        if px and px > 0:
            entry["price"] = round(px, 2)
        if entry:
            hourly[ts] = entry

    return {
        "exchange": "bybit",
        "status": "ok" if hourly and not errors else ("partial" if hourly else "error"),
        "endpoints": endpoints,
        "hourly": hourly,
        "continuous_oi": any("oi_usd" in v for v in hourly.values()),
        "has_volume": any("volume_usd" in v for v in hourly.values()),
        "has_price": any("price" in v for v in hourly.values()),
        "has_long_liq": False,
        "errors": errors,
    }


# ---------------------------------------------------------------------------
# Merge, Aggregation, and Safe Persistence
# ---------------------------------------------------------------------------


def load_existing(path: Path) -> dict[str, Any] | None:
    """Load existing derivatives.json safely if present and valid."""
    if not path.exists():
        return None
    try:
        with path.open("r", encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, dict) and isinstance(data.get("series"), list):
            return data
    except Exception:
        return None
    return None


def compute_coverage_days(rows: list[dict[str, Any]], field: str) -> float:
    """Compute span in days covered by non-null values of a series field."""
    non_null_ts = [int(r["ts"]) for r in rows if safe_float(r.get(field)) is not None]
    if not non_null_ts:
        return 0.0
    span_hours = (max(non_null_ts) - min(non_null_ts)) / 3600.0 + 1.0
    return round(span_hours / 24.0, 2)


def build_payload(
    collector_results: list[dict[str, Any]],
    prior_data: dict[str, Any] | None,
    now_iso: str,
) -> dict[str, Any]:
    """Merge new exchange snapshots with existing history and compute unified series."""
    by_name = {res["exchange"]: res for res in collector_results}

    # Preserve prior hourly per-exchange breakdown
    merged_hours: dict[int, dict[str, Any]] = {}
    if prior_data:
        for row in prior_data.get("series", []):
            ts_raw = row.get("ts")
            if ts_raw is None:
                continue
            ts = hour_floor_s(int(ts_raw))
            merged_hours[ts] = {
                "prior_price": safe_float(row.get("btc_price")),
                "exchanges": {
                    ex: dict(vals)
                    for ex, vals in (row.get("exchanges") or {}).items()
                    if isinstance(vals, dict)
                },
            }

    # Check if any primary collector produced fresh records
    any_fresh = any(bool(res.get("hourly")) for res in collector_results)
    if not any_fresh:
        if prior_data:
            preserved = dict(prior_data)
            meta = dict(preserved.get("metadata") or {})
            meta["generated_at_utc"] = now_iso
            meta["status"] = "degraded_preserved"
            meta["errors"] = [
                f"{res['exchange']}: {'; '.join(res.get('errors') or [res.get('status', 'failed')])}"
                for res in collector_results
            ]
            meta["exchanges"] = {
                res["exchange"]: {
                    "status": res.get("status"),
                    "http_status": res.get("http_status"),
                    "errors": res.get("errors", []),
                    "endpoints": res.get("endpoints", {}),
                }
                for res in collector_results
            }
            preserved["metadata"] = meta
            return preserved
        raise RuntimeError("All derivative collectors failed and no prior snapshot exists.")

    # Merge new exchange data into hourly buckets
    for res in collector_results:
        ex_name = res["exchange"]
        for ts_raw, vals in res.get("hourly", {}).items():
            ts = hour_floor_s(int(ts_raw))
            slot = merged_hours.setdefault(ts, {"exchanges": {}})
            ex_slot = slot["exchanges"].setdefault(ex_name, {})
            for k, v in vals.items():
                val_f = safe_float(v)
                if val_f is not None and val_f >= 0:
                    if k == "long_liq_usd":
                        # Only update liquidation bucket if new value is strictly positive
                        # or slot doesn't already have a positive prior accumulation
                        prev_val = safe_float(ex_slot.get(k))
                        if val_f > 0 or prev_val is None or prev_val == 0:
                            ex_slot[k] = round(val_f, 2)
                    else:
                        ex_slot[k] = round(val_f, 2)

    # Determine which exchanges provide continuous historical OI curves (no cliff-jump)
    continuous_oi_exchanges: list[str] = []
    for ex_name in ("okx", "gate", "binance", "bybit"):
        res = by_name.get(ex_name, {})
        has_hist = res.get("continuous_oi") or any(
            "oi_usd" in (slot["exchanges"].get(ex_name) or {})
            for slot in merged_hours.values()
        )
        # Ensure exchange has at least 24 hours of historical OI before joining continuous sum
        ex_oi_hours = sum(
            1
            for slot in merged_hours.values()
            if safe_float((slot["exchanges"].get(ex_name) or {}).get("oi_usd")) is not None
        )
        if has_hist and ex_oi_hours >= 24:
            continuous_oi_exchanges.append(ex_name)

    sorted_ts = sorted(merged_hours.keys())
    if len(sorted_ts) > RETENTION_HOURS:
        sorted_ts = sorted_ts[-RETENTION_HOURS:]

    series: list[dict[str, Any]] = []
    for ts in sorted_ts:
        slot = merged_hours[ts]
        exs = slot["exchanges"]

        # Price priority: OKX swap -> Gate USDT -> Binance UM -> Bybit linear -> Deribit perp -> prior
        btc_price: float | None = None
        for ex_pref in ("okx", "gate", "binance", "bybit", "deribit"):
            p = safe_float((exs.get(ex_pref) or {}).get("price"))
            if p is not None and p > 0:
                btc_price = round(p, 2)
                break
        if btc_price is None:
            btc_price = safe_float(slot.get("prior_price"))

        # Open Interest (continuous multi-exchange sum; missing stays None)
        oi_parts = [
            safe_float((exs.get(ex_name) or {}).get("oi_usd"))
            for ex_name in continuous_oi_exchanges
        ]
        oi_valid = [v for v in oi_parts if v is not None and v >= 0]
        oi_usd = round(sum(oi_valid), 2) if oi_valid else None
        oi_btc = round(oi_usd / btc_price, 4) if (oi_usd is not None and btc_price and btc_price > 0) else None

        # Futures Volume (sum all available exchanges)
        vol_valid = [
            v
            for ex_name, ex_vals in exs.items()
            for v in [safe_float(ex_vals.get("volume_usd"))]
            if v is not None and v >= 0
        ]
        volume_usd = round(sum(vol_valid), 2) if vol_valid else None
        volume_btc = round(volume_usd / btc_price, 4) if (volume_usd is not None and btc_price and btc_price > 0) else None

        # Long Liquidations (strictly USD, strictly separated from volume & short liquidations)
        liq_valid = [
            v
            for ex_name, ex_vals in exs.items()
            for v in [safe_float(ex_vals.get("long_liq_usd"))]
            if v is not None and v >= 0
        ]
        long_liq_usd = round(sum(liq_valid), 2) if liq_valid else None

        series.append(
            {
                "ts": ts,
                "time": ts_to_iso(ts),
                "btc_price": btc_price,
                "oi_usd": oi_usd,
                "oi_btc": oi_btc,
                "volume_usd": volume_usd,
                "volume_btc": volume_btc,
                "long_liq_usd": long_liq_usd,
                "exchanges": exs,
            }
        )

    # Coverage summary
    covered_price = [ex for ex in ("okx", "gate", "binance", "bybit", "deribit") if any(
        safe_float((r["exchanges"].get(ex) or {}).get("price")) is not None for r in series
    )]
    covered_vol = [ex for ex in ("okx", "gate", "binance", "bybit", "deribit") if any(
        safe_float((r["exchanges"].get(ex) or {}).get("volume_usd")) is not None for r in series
    )]
    covered_oi_snap = list(dict.fromkeys(
        continuous_oi_exchanges
        + ([ "deribit" ] if by_name.get("deribit", {}).get("live_oi_snapshot_usd") is not None else [])
    ))
    covered_liq = [ex for ex in ("okx", "gate", "binance", "bybit") if any(
        safe_float((r["exchanges"].get(ex) or {}).get("long_liq_usd")) is not None for r in series
    )]

    # Build OKX-specific & Gate-specific liq coverage days honestly
    okx_liq_days = compute_coverage_days(
        [{"ts": r["ts"], "val": (r["exchanges"].get("okx") or {}).get("long_liq_usd")} for r in series],
        "val",
    )
    gate_liq_days = compute_coverage_days(
        [{"ts": r["ts"], "val": (r["exchanges"].get("gate") or {}).get("long_liq_usd")} for r in series],
        "val",
    )
    total_liq_days = compute_coverage_days(series, "long_liq_usd")

    latest_row = series[-1] if series else {}
    deribit_live_oi = by_name.get("deribit", {}).get("live_oi_snapshot_usd")

    metadata = {
        "schema_version": 1,
        "generated_at_utc": now_iso,
        "last_success_utc": now_iso,
        "status": "ok" if not any(r.get("errors") for r in collector_results if r.get("status") != "geo_restricted") else "partial_ok",
        "granularity": "1h",
        "points_count": len(series),
        "retention_hours_max": RETENTION_HOURS,
        "covered_exchanges": {
            "price": covered_price,
            "oi_continuous": continuous_oi_exchanges,
            "oi_snapshot": covered_oi_snap,
            "volume": covered_vol,
            "long_liquidations": covered_liq,
        },
        "coverage_days": {
            "price": compute_coverage_days(series, "btc_price"),
            "oi": compute_coverage_days(series, "oi_usd"),
            "volume": compute_coverage_days(series, "volume_usd"),
            "long_liquidations": total_liq_days,
            "long_liquidations_okx_days": okx_liq_days,
            "long_liquidations_gate_days": gate_liq_days,
        },
        "oi_aggregation_note": (
            f"Continuous 30d OI aggregates {' + '.join(x.upper() for x in continuous_oi_exchanges)}. "
            "Deribit live BTC futures OI is tracked in live_snapshot and hourly snapshots without creating cliff jumps in 30d curve."
        ),
        "liquidation_note": (
            f"Long Liquidations only (side=SELL / posSide=long). "
            f"Gate.io 1h stats cover {gate_liq_days:.2f}d; OKX public liquidation-orders captures active filled events ({okx_liq_days:.2f}d) and accumulates hourly forward."
        ),
        "latest_snapshot": {
            "time": latest_row.get("time"),
            "btc_price": latest_row.get("btc_price"),
            "oi_usd": latest_row.get("oi_usd"),
            "oi_btc": latest_row.get("oi_btc"),
            "volume_usd": latest_row.get("volume_usd"),
            "volume_btc": latest_row.get("volume_btc"),
            "long_liq_usd": latest_row.get("long_liq_usd"),
            "deribit_live_oi_usd": deribit_live_oi,
            "combined_live_oi_with_deribit_usd": (
                round(latest_row["oi_usd"] + deribit_live_oi, 2)
                if latest_row.get("oi_usd") is not None and deribit_live_oi is not None
                else latest_row.get("oi_usd")
            ),
        },
        "exchanges": {
            res["exchange"]: {
                "status": res.get("status"),
                "http_status": res.get("http_status"),
                "continuous_oi": res.get("continuous_oi"),
                "has_volume": res.get("has_volume"),
                "has_price": res.get("has_price"),
                "has_long_liq": res.get("has_long_liq"),
                "hours_collected": len(res.get("hourly", {})),
                "endpoints": res.get("endpoints", {}),
                "errors": res.get("errors", []),
            }
            for res in collector_results
        },
        "errors": [
            f"{res['exchange']}: {err}"
            for res in collector_results
            for err in res.get("errors", [])
        ],
    }

    return {
        "metadata": metadata,
        "series": series,
    }


def main() -> int:
    OUTPUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    now_s = int(time.time())
    now_iso = utc_now_iso()
    prior = load_existing(OUTPUT_PATH)

    session = requests.Session()
    results = [
        collect_okx(session, now_s),
        collect_gate(session, now_s),
        collect_deribit(session, now_s),
        collect_binance(session, now_s),
        collect_bybit(session, now_s),
    ]

    for res in results:
        print(
            f"[{res['exchange'].upper()}] status={res['status']} "
            f"hours={len(res.get('hourly', {}))} errors={len(res.get('errors', []))}"
        )
        for err in res.get("errors", []):
            print(f"  -> {err}")

    payload = build_payload(results, prior, now_iso)
    tmp_path = OUTPUT_PATH.with_suffix(".json.tmp")
    with tmp_path.open("w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False, separators=(",", ":"))
    tmp_path.replace(OUTPUT_PATH)

    meta = payload["metadata"]
    print(
        f"Saved {OUTPUT_PATH} ({OUTPUT_PATH.stat().st_size:,} bytes) | "
        f"points={meta['points_count']} | status={meta['status']} | "
        f"coverage_days={meta.get('coverage_days')}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
