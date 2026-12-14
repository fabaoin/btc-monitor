"""Standalone collector for the BTC Bottom & Spot Accumulation Watch dashboard.

Reads free public endpoints (with per-source fault-tolerant fallback preserving
prior valid fields in data/bottom_watch.json, strictly avoiding fake numbers):
1. MVRV Z-Score anchor (CLI --mvrv > env MVRV_Z_SCORE > non-delayed live API >
   data/bottom_watch_config.json > default -0.12)
2. Binance Spot 1W klines (volume vs 20W MA + bearish/lower-wick capitulation)
3. Binance Spot 1D & 1W klines (Wilder RSI(14) bullish divergence + EMA21/MA50 filter)
4. OKX / Bybit perpetual funding rate + read-only 24h long liquidations from derivatives.json

Outputs atomically to data/bottom_watch.json without altering any existing module files.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import time
from typing import Any

import requests

ROOT_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT_DIR / "data"
DEFAULT_CONFIG_PATH = DATA_DIR / "bottom_watch_config.json"
OUTPUT_PATH = DATA_DIR / "bottom_watch.json"
DERIVATIVES_PATH = DATA_DIR / "derivatives.json"

BINANCE_BASE_URLS = (
    "https://data-api.binance.vision",
    "https://api.binance.com",
)
BITCOIN_DATA_MVRV_URL = "https://bitcoin-data.com/v1/mvrv-zscore/last"
OKX_FUNDING_CURRENT_URL = "https://www.okx.com/api/v5/public/funding-rate"
OKX_FUNDING_HISTORY_URL = "https://www.okx.com/api/v5/public/funding-rate-history"
BYBIT_TICKER_URL = "https://api.bybit.com/v5/market/tickers"

DEFAULT_MVRV_REFERENCE = -0.12
USER_AGENT = "Mozilla/5.0 (compatible; BTCMonitor/1.0; +https://github.com/fabaoin/btc-monitor)"


def utc_now() -> datetime:
    """Return current UTC datetime."""
    return datetime.now(timezone.utc)


def ms_to_date_utc(ms: int) -> str:
    """Convert epoch milliseconds to UTC YYYY-MM-DD."""
    return datetime.fromtimestamp(ms / 1000.0, tz=timezone.utc).strftime("%Y-%m-%d")


def ms_to_iso_utc(ms: int) -> str:
    """Convert epoch milliseconds to UTC ISO-8601 string."""
    return datetime.fromtimestamp(ms / 1000.0, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def finite_or_none(val: Any) -> float | None:
    """Convert value to finite float, returning None for missing or non-finite inputs."""
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, str) and not val.strip():
        return None
    try:
        num = float(val)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


def round_or_none(val: float | None, digits: int = 4) -> float | None:
    """Round finite float or preserve None."""
    if val is None:
        return None
    return round(val, digits)


def load_json_safe(path: Path) -> dict[str, Any]:
    """Load JSON file as dict if valid, else return {}."""
    if not path.exists():
        return {}
    try:
        with path.open("r", encoding="utf-8") as fh:
            obj = json.load(fh)
        return obj if isinstance(obj, dict) else {}
    except Exception:
        return {}


def save_json_atomic(path: Path, payload: dict[str, Any]) -> int:
    """Write JSON atomically forbidding NaN/Infinity and return byte size."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(".json.tmp")
    with tmp_path.open("w", encoding="utf-8", newline="\n") as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=2, allow_nan=False)
        fh.write("\n")
    os.replace(tmp_path, path)
    return path.stat().st_size


def request_json(
    session: requests.Session,
    url: str,
    *,
    params: dict[str, Any] | None = None,
    timeout: float = 12.0,
    max_retries: int = 3,
) -> Any:
    """HTTP GET with exponential backoff for transient errors."""
    last_exc: Exception | None = None
    for attempt in range(max_retries):
        try:
            resp = session.get(url, params=params, timeout=timeout)
            if resp.status_code in (429, 418) or 500 <= resp.status_code < 600:
                resp.close()
                if attempt < max_retries - 1:
                    time.sleep(min(1.5 * (2**attempt), 8.0))
                    continue
            resp.raise_for_status()
            return resp.json()
        except Exception as exc:
            last_exc = exc
            if isinstance(exc, requests.HTTPError) and exc.response is not None:
                if exc.response.status_code in (400, 401, 403, 404, 451):
                    raise
            if attempt < max_retries - 1:
                time.sleep(min(1.0 * (2**attempt), 5.0))
    assert last_exc is not None
    raise last_exc


def fetch_binance_klines(
    session: requests.Session,
    interval: str,
    limit: int,
) -> tuple[list[dict[str, Any]], str]:
    """Fetch Binance Spot BTCUSDT klines ascending across fallback endpoints."""
    errors: list[str] = []
    for base in BINANCE_BASE_URLS:
        url = f"{base}/api/v3/klines"
        try:
            raw = request_json(
                session,
                url,
                params={"symbol": "BTCUSDT", "interval": interval, "limit": limit},
                timeout=14.0,
            )
            if not isinstance(raw, list) or not raw:
                raise ValueError("Empty kline list")
            candles = [
                {
                    "open_time_ms": int(r[0]),
                    "close_time_ms": int(r[6]),
                    "date": ms_to_date_utc(int(r[0])),
                    "open": float(r[1]),
                    "high": float(r[2]),
                    "low": float(r[3]),
                    "close": float(r[4]),
                    "volume": float(r[5]),
                    "quote_volume": float(r[7]),
                }
                for r in raw
            ]
            candles.sort(key=lambda c: c["open_time_ms"])
            return candles, base
        except Exception as exc:
            errors.append(f"{base}: {exc}")
    raise RuntimeError("Binance klines failed: " + " | ".join(errors))


def compute_wilder_rsi(closes: list[float], period: int = 14) -> list[float | None]:
    """Compute Wilder's RSI(14) aligned with closes."""
    n = len(closes)
    out: list[float | None] = [None] * n
    if n <= period:
        return out

    gains = [max(0.0, closes[i] - closes[i - 1]) for i in range(1, period + 1)]
    losses = [max(0.0, closes[i - 1] - closes[i]) for i in range(1, period + 1)]
    avg_gain = sum(gains) / period
    avg_loss = sum(losses) / period

    def calc_rsi(ag: float, al: float) -> float:
        if al == 0.0:
            return 100.0 if ag > 0.0 else 50.0
        rs = ag / al
        return 100.0 - (100.0 / (1.0 + rs))

    out[period] = calc_rsi(avg_gain, avg_loss)
    for i in range(period + 1, n):
        diff = closes[i] - closes[i - 1]
        gain = max(0.0, diff)
        loss = max(0.0, -diff)
        avg_gain = ((avg_gain * (period - 1)) + gain) / period
        avg_loss = ((avg_loss * (period - 1)) + loss) / period
        out[i] = calc_rsi(avg_gain, avg_loss)
    return out


def compute_ema_series(closes: list[float], period: int) -> list[float | None]:
    """Compute EMA(period) seeded with SMA(period)."""
    n = len(closes)
    out: list[float | None] = [None] * n
    if n < period:
        return out
    ema = sum(closes[:period]) / period
    out[period - 1] = ema
    k = 2.0 / (period + 1.0)
    for i in range(period, n):
        ema = closes[i] * k + ema * (1.0 - k)
        out[i] = ema
    return out


def compute_sma_series(closes: list[float], period: int) -> list[float | None]:
    """Compute rolling SMA(period)."""
    n = len(closes)
    out: list[float | None] = [None] * n
    if n < period:
        return out
    running = sum(closes[:period])
    out[period - 1] = running / period
    for i in range(period, n):
        running += closes[i] - closes[i - period]
        out[i] = running / period
    return out


def detect_bullish_rsi_divergence(
    candles: list[dict[str, Any]],
    rsi_series: list[float | None],
    *,
    lookback_bars: int,
    left: int,
    right: int,
    max_recent_pivot_age: int,
) -> dict[str, Any]:
    """Detect bullish RSI(14) divergence near <=35 oversold zone across confirmed swing lows."""
    n = len(candles)
    if n < max(25, left + right + 10):
        return {"detected": False, "forming": False, "detail": None}

    start_idx = max(left, n - lookback_bars)
    end_idx = n - 1 - right
    pivots: list[int] = []
    for i in range(start_idx, end_idx + 1):
        if rsi_series[i] is None:
            continue
        li = candles[i]["low"]
        is_pivot = True
        for j in range(i - left, i + right + 1):
            if j == i:
                continue
            if candles[j]["low"] < li:
                is_pivot = False
                break
        if is_pivot:
            pivots.append(i)

    best_pair: tuple[int, int] | None = None
    for idx_b in range(len(pivots) - 1, -1, -1):
        p2 = pivots[idx_b]
        if (n - 1 - p2) > max_recent_pivot_age:
            break
        r2 = rsi_series[p2]
        if r2 is None:
            continue
        for idx_a in range(idx_b - 1, -1, -1):
            p1 = pivots[idx_a]
            if (p2 - p1) < max(3, left + right):
                continue
            r1 = rsi_series[p1]
            if r1 is None:
                continue
            price_lower = (
                candles[p2]["low"] < candles[p1]["low"] * 0.998
                or candles[p2]["close"] < candles[p1]["close"] * 0.998
            )
            rsi_higher = r2 > r1 + 0.5
            in_oversold_zone = r1 <= 35.0 and r2 <= 38.0
            if price_lower and rsi_higher and in_oversold_zone:
                best_pair = (p1, p2)
                break
        if best_pair is not None:
            break

    if best_pair is not None:
        p1, p2 = best_pair
        return {
            "detected": True,
            "forming": False,
            "pivot1_date": candles[p1]["date"],
            "pivot1_low": round(candles[p1]["low"], 2),
            "pivot1_rsi": round(float(rsi_series[p1]), 2),
            "pivot2_date": candles[p2]["date"],
            "pivot2_low": round(candles[p2]["low"], 2),
            "pivot2_rsi": round(float(rsi_series[p2]), 2),
        }

    # Check if latest closed candle itself forms a live higher-RSI lower-low vs most recent pivot
    last_i = n - 1
    r_last = rsi_series[last_i]
    if r_last is not None and pivots:
        for p1 in reversed(pivots):
            if (last_i - p1) < max(3, left + right):
                continue
            r1 = rsi_series[p1]
            if r1 is None:
                continue
            if (
                (candles[last_i]["low"] < candles[p1]["low"] * 0.998 or candles[last_i]["close"] < candles[p1]["close"] * 0.998)
                and r_last > r1 + 0.5
                and r1 <= 35.0
                and r_last <= 38.0
            ):
                return {
                    "detected": False,
                    "forming": True,
                    "pivot1_date": candles[p1]["date"],
                    "pivot1_low": round(candles[p1]["low"], 2),
                    "pivot1_rsi": round(r1, 2),
                    "pivot2_date": candles[last_i]["date"],
                    "pivot2_low": round(candles[last_i]["low"], 2),
                    "pivot2_rsi": round(r_last, 2),
                }

    return {"detected": False, "forming": False, "detail": None}


def evaluate_mvrv_signal(
    session: requests.Session,
    prev_section: dict[str, Any] | None,
    *,
    cli_mvrv: float | None = None,
    config_path: Path = DEFAULT_CONFIG_PATH,
) -> dict[str, Any]:
    """Evaluate Signal 1: On-chain MVRV Z-Score (<0 green, 0..0.30 yellow, >0.30 gray)."""
    api_ref: dict[str, Any] = {
        "endpoint": BITCOIN_DATA_MVRV_URL,
        "status": "error",
        "value": None,
        "date": None,
        "delayed": None,
        "note": None,
        "error": None,
    }
    try:
        payload = request_json(session, BITCOIN_DATA_MVRV_URL, timeout=12.0)
        if not isinstance(payload, dict):
            raise ValueError("Unexpected MVRV API payload")
        api_val = finite_or_none(payload.get("mvrvZscore"))
        api_ref.update(
            {
                "status": "ok",
                "value": round_or_none(api_val, 4),
                "date": payload.get("d"),
                "delayed": bool(payload.get("delayed")),
                "note": payload.get("message") or "bitcoin-data.com free tier",
                "error": None,
            }
        )
    except Exception as exc:
        if prev_section and isinstance(prev_section.get("api_reference"), dict):
            api_ref = dict(prev_section["api_reference"])
            api_ref["error"] = f"Refresh failed (preserved prior): {exc}"
        else:
            api_ref["error"] = str(exc)

    env_mvrv = finite_or_none(os.environ.get("MVRV_Z_SCORE"))
    cfg = load_json_safe(config_path)
    cfg_mvrv = finite_or_none(cfg.get("mvrv_z_score"))
    today_utc = utc_now().strftime("%Y-%m-%d")

    # Priority: CLI --mvrv > env MVRV_Z_SCORE > non-delayed live API > config file > default -0.12
    if cli_mvrv is not None:
        eff_val = float(cli_mvrv)
        eff_source = "cli_override"
        eff_date = today_utc
    elif env_mvrv is not None:
        eff_val = float(env_mvrv)
        eff_source = "env_override"
        eff_date = today_utc
    elif api_ref.get("status") == "ok" and api_ref.get("delayed") is False and api_ref.get("value") is not None:
        eff_val = float(api_ref["value"])
        eff_source = "bitcoin_data_live"
        eff_date = api_ref.get("date")
    elif cfg_mvrv is not None:
        eff_val = float(cfg_mvrv)
        eff_source = "config_file"
        eff_date = str(cfg.get("updated_at") or today_utc)
    else:
        eff_val = DEFAULT_MVRV_REFERENCE
        eff_source = "reference_default"
        eff_date = today_utc

    if eff_val < 0.0:
        light = "green"
        label = "已触发 (深度低估区 < 0)"
    elif eff_val <= 0.30:
        light = "yellow"
        label = "接近低估区 (0 ~ 0.30)"
    else:
        light = "gray"
        label = "常规估值区 (> 0.30)"

    return {
        "light": light,
        "label": label,
        "effective_value": round(eff_val, 4),
        "effective_source": eff_source,
        "effective_date": eff_date,
        "default_reference_value": cfg_mvrv if cfg_mvrv is not None else DEFAULT_MVRV_REFERENCE,
        "thresholds": {"green": "< 0", "yellow": "0 ~ 0.30", "gray": "> 0.30"},
        "api_reference": api_ref,
    }


def build_weekly_metrics(candles: list[dict[str, Any]], now_ms: int) -> dict[str, Any]:
    """Compute Signal 2: 1W capitulation volume ratio vs 20W MA and candle shape."""
    closed = [c for c in candles if c["close_time_ms"] < now_ms]
    unclosed = candles[-1] if candles and candles[-1]["close_time_ms"] >= now_ms else None

    if len(closed) < 22:
        raise ValueError(f"Insufficient closed 1W candles: {len(closed)}")

    def wick_stats(c: dict[str, Any]) -> dict[str, Any]:
        rng = c["high"] - c["low"]
        body = abs(c["close"] - c["open"])
        lower_wick = max(0.0, min(c["open"], c["close"]) - c["low"])
        lower_ratio = (lower_wick / rng) if rng > 0 else 0.0
        is_bearish = c["close"] < c["open"]
        is_long_wick = rng > 0 and lower_ratio >= 0.35 and lower_wick >= body
        return {
            "is_bearish": is_bearish,
            "lower_wick_ratio": round(lower_ratio, 4),
            "is_long_lower_wick": is_long_wick,
            "body_pct": round(((c["close"] - c["open"]) / c["open"]) * 100.0, 2) if c["open"] > 0 else 0.0,
        }

    recent_weeks: list[dict[str, Any]] = []
    start_rec = max(20, len(closed) - 6)
    for idx in range(start_rec, len(closed)):
        c = closed[idx]
        ma20 = sum(x["volume"] for x in closed[idx - 20 : idx]) / 20.0
        vol_ratio = (c["volume"] / ma20) if ma20 > 0 else None
        ws = wick_stats(c)
        recent_weeks.append(
            {
                "week_start": c["date"],
                "open": round(c["open"], 2),
                "high": round(c["high"], 2),
                "low": round(c["low"], 2),
                "close": round(c["close"], 2),
                "volume_btc": round(c["volume"], 2),
                "ma20_volume_btc": round(ma20, 2),
                "vol_ratio_ma20": round_or_none(vol_ratio, 3),
                "is_closed": True,
                **ws,
            }
        )

    latest_closed = recent_weeks[-1]
    closed_ma20 = latest_closed["ma20_volume_btc"]
    closed_ratio = latest_closed["vol_ratio_ma20"]

    unclosed_info: dict[str, Any] | None = None
    if unclosed is not None:
        ma20_curr = sum(x["volume"] for x in closed[-20:]) / 20.0
        u_ratio = (unclosed["volume"] / ma20_curr) if ma20_curr > 0 else None
        uws = wick_stats(unclosed)
        unclosed_info = {
            "week_start": unclosed["date"],
            "open": round(unclosed["open"], 2),
            "high": round(unclosed["high"], 2),
            "low": round(unclosed["low"], 2),
            "close": round(unclosed["close"], 2),
            "volume_btc": round(unclosed["volume"], 2),
            "ma20_volume_btc": round(ma20_curr, 2),
            "vol_ratio_ma20": round_or_none(u_ratio, 3),
            "is_closed": False,
            **uws,
        }

    if closed_ratio is not None and latest_closed["is_bearish"] and closed_ratio >= 1.8:
        light = "green"
        label = f"已触发 (周线收阴且放量 {closed_ratio:.2f}x MA20)"
    elif (
        unclosed_info is not None
        and unclosed_info.get("vol_ratio_ma20") is not None
        and unclosed_info["vol_ratio_ma20"] >= 1.5
        and unclosed_info["is_long_lower_wick"]
    ):
        light = "yellow"
        label = f"盘中放量长下影待收盘 ({unclosed_info['vol_ratio_ma20']:.2f}x MA20)"
    elif (
        closed_ratio is not None
        and closed_ratio >= 1.5
        and (latest_closed["is_bearish"] or latest_closed["is_long_lower_wick"])
    ):
        light = "yellow"
        label = f"周线温和放量未达1.8x ({closed_ratio:.2f}x MA20)"
    else:
        light = "gray"
        label = f"未出清 (最近收盘周量 {closed_ratio:.2f}x MA20)" if closed_ratio is not None else "数据不足"

    return {
        "light": light,
        "label": label,
        "latest_closed_week": latest_closed,
        "current_unclosed_week": unclosed_info,
        "recent_weeks": recent_weeks,
        "ma20_volume_btc": closed_ma20,
    }


def build_daily_and_rsi_metrics(
    daily_candles: list[dict[str, Any]],
    weekly_candles: list[dict[str, Any]],
    now_ms: int,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Compute Signal 3 (1D/1W RSI14 divergence) and Aux Daily EMA21/MA50 status."""
    d_closed = [c for c in daily_candles if c["close_time_ms"] < now_ms]
    w_closed = [c for c in weekly_candles if c["close_time_ms"] < now_ms]

    d_closes_all = [c["close"] for c in daily_candles]
    d_closes_closed = [c["close"] for c in d_closed]
    w_closes_closed = [c["close"] for c in w_closed]

    d_rsi_closed = compute_wilder_rsi(d_closes_closed, 14)
    w_rsi_closed = compute_wilder_rsi(w_closes_closed, 14)

    d_div = detect_bullish_rsi_divergence(
        d_closed, d_rsi_closed, lookback_bars=65, left=2, right=2, max_recent_pivot_age=20
    )
    w_div = detect_bullish_rsi_divergence(
        w_closed, w_rsi_closed, lookback_bars=36, left=1, right=1, max_recent_pivot_age=8
    )

    d_rsi_latest = d_rsi_closed[-1] if d_rsi_closed else None
    w_rsi_latest = w_rsi_closed[-1] if w_rsi_closed else None

    if d_div.get("detected") or w_div.get("detected"):
        which = "日线" if d_div.get("detected") else "周线"
        if d_div.get("detected") and w_div.get("detected"):
            which = "日/周线双级别"
        light = "green"
        label = f"已触发 ({which} RSI14 底背离)"
    elif (
        (d_rsi_latest is not None and d_rsi_latest < 30.0)
        or (w_rsi_latest is not None and w_rsi_latest < 30.0)
    ):
        light = "yellow"
        label = "进入超卖区 (RSI14 < 30，暂未确认底背离)"
    elif d_div.get("forming") or w_div.get("forming"):
        light = "yellow"
        label = "酝酿低位底背离结构 (待进一步确认)"
    else:
        light = "gray"
        label = f"常规动能 (日线 RSI {d_rsi_latest:.1f})" if d_rsi_latest is not None else "数据不足"

    rsi_signal = {
        "light": light,
        "label": label,
        "daily_rsi14": round_or_none(d_rsi_latest, 2),
        "daily_date": d_closed[-1]["date"] if d_closed else None,
        "weekly_rsi14": round_or_none(w_rsi_latest, 2),
        "weekly_date": w_closed[-1]["date"] if w_closed else None,
        "daily_divergence": d_div,
        "weekly_divergence": w_div,
    }

    ema21_closed = compute_ema_series(d_closes_closed, 21)
    sma50_closed = compute_sma_series(d_closes_closed, 50)
    ema21_val = ema21_closed[-1] if ema21_closed else None
    ma50_val = sma50_closed[-1] if sma50_closed else None

    spot_close = d_closes_all[-1] if d_closes_all else None
    ref_close = d_closes_closed[-1] if d_closes_closed else spot_close

    consec_ema21 = 0
    for c_val, e_val in zip(reversed(d_closes_closed), reversed(ema21_closed)):
        if e_val is None or c_val <= e_val:
            break
        consec_ema21 += 1

    consec_ma50 = 0
    for c_val, m_val in zip(reversed(d_closes_closed), reversed(sma50_closed)):
        if m_val is None or c_val <= m_val:
            break
        consec_ma50 += 1

    above_ema21 = bool(spot_close is not None and ema21_val is not None and spot_close >= ema21_val)
    above_ma50 = bool(spot_close is not None and ma50_val is not None and spot_close >= ma50_val)

    if above_ema21 and above_ma50:
        ma_status = "above_both"
        ma_label = "已站上 EMA21 与 MA50（偏强右侧结构）"
    elif above_ema21:
        ma_status = "above_ema21_only"
        ma_label = "站上 EMA21，仍在 MA50 下方"
    elif above_ma50:
        ma_status = "above_ma50_only"
        ma_label = "站上 MA50，位于 EMA21 下方"
    else:
        ma_status = "below_both"
        ma_label = "位于 EMA21 与 MA50 下方（左侧探底期）"

    ma_filter = {
        "spot_close_usd": round_or_none(spot_close, 2),
        "closed_date": d_closed[-1]["date"] if d_closed else None,
        "closed_price_usd": round_or_none(ref_close, 2),
        "ema21_usd": round_or_none(ema21_val, 2),
        "ma50_usd": round_or_none(ma50_val, 2),
        "vs_ema21_pct": (
            round(((spot_close - ema21_val) / ema21_val) * 100.0, 2)
            if spot_close is not None and ema21_val
            else None
        ),
        "vs_ma50_pct": (
            round(((spot_close - ma50_val) / ma50_val) * 100.0, 2)
            if spot_close is not None and ma50_val
            else None
        ),
        "above_ema21": above_ema21,
        "above_ma50": above_ma50,
        "consecutive_closed_days_above_ema21": consec_ema21,
        "consecutive_closed_days_above_ma50": consec_ma50,
        "status": ma_status,
        "label": ma_label,
    }

    return rsi_signal, ma_filter


def evaluate_funding_and_liq(
    session: requests.Session,
    prev_aux: dict[str, Any] | None,
) -> dict[str, Any]:
    """Fetch public perpetual funding rate (OKX/Bybit) and read 24h long liquidations."""
    funding: dict[str, Any] = {
        "status": "error",
        "source": None,
        "current_rate_8h_pct": None,
        "avg_24h_rate_8h_pct": None,
        "annualized_pct": None,
        "funding_time_utc": None,
        "error": None,
    }

    try:
        cur = request_json(
            session, OKX_FUNDING_CURRENT_URL, params={"instId": "BTC-USDT-SWAP"}, timeout=10.0
        )
        hist = request_json(
            session,
            OKX_FUNDING_HISTORY_URL,
            params={"instId": "BTC-USDT-SWAP", "limit": 3},
            timeout=10.0,
        )
        cur_row = (cur.get("data") or [{}])[0]
        hist_rows = hist.get("data") or []
        cur_rate = finite_or_none(cur_row.get("fundingRate"))
        hist_rates = [finite_or_none(r.get("realizedRate") or r.get("fundingRate")) for r in hist_rows]
        valid_hist = [x for x in hist_rates if x is not None]
        avg_24h = (sum(valid_hist) / len(valid_hist)) if valid_hist else cur_rate
        ft_ms = finite_or_none(cur_row.get("fundingTime"))
        if cur_rate is None:
            raise ValueError("Missing OKX fundingRate")
        funding.update(
            {
                "status": "ok",
                "source": "OKX BTC-USDT-SWAP",
                "current_rate_8h_pct": round(cur_rate * 100.0, 5),
                "avg_24h_rate_8h_pct": round_or_none(avg_24h * 100.0 if avg_24h is not None else None, 5),
                "annualized_pct": round(cur_rate * 3.0 * 365.0 * 100.0, 2),
                "funding_time_utc": ms_to_iso_utc(int(ft_ms)) if ft_ms else None,
                "error": None,
            }
        )
    except Exception as okx_exc:
        try:
            bybit = request_json(
                session,
                BYBIT_TICKER_URL,
                params={"category": "linear", "symbol": "BTCUSDT"},
                timeout=10.0,
            )
            row = ((bybit.get("result") or {}).get("list") or [{}])[0]
            rate = finite_or_none(row.get("fundingRate"))
            if rate is None:
                raise ValueError("Missing Bybit fundingRate")
            funding.update(
                {
                    "status": "ok",
                    "source": "Bybit BTCUSDT Linear",
                    "current_rate_8h_pct": round(rate * 100.0, 5),
                    "avg_24h_rate_8h_pct": round(rate * 100.0, 5),
                    "annualized_pct": round(rate * 3.0 * 365.0 * 100.0, 2),
                    "funding_time_utc": None,
                    "error": None,
                }
            )
        except Exception as bybit_exc:
            if prev_aux and isinstance(prev_aux.get("funding"), dict) and prev_aux["funding"].get("status") == "ok":
                funding = dict(prev_aux["funding"])
                funding["error"] = f"Preserved prior (OKX: {okx_exc}; Bybit: {bybit_exc})"
            else:
                funding["error"] = f"OKX: {okx_exc}; Bybit: {bybit_exc}"

    deriv = load_json_safe(DERIVATIVES_PATH)
    d_series = deriv.get("series") or []
    liq_24h_usd: float | None = None
    vol_24h_usd: float | None = None
    oi_usd: float | None = None
    deriv_time: str | None = None
    if d_series:
        recent24 = d_series[-24:]
        liq_vals = [finite_or_none(r.get("long_liq_usd")) for r in recent24]
        vol_vals = [finite_or_none(r.get("volume_usd")) for r in recent24]
        if any(v is not None for v in liq_vals):
            liq_24h_usd = round(sum(v for v in liq_vals if v is not None), 2)
        if any(v is not None for v in vol_vals):
            vol_24h_usd = round(sum(v for v in vol_vals if v is not None), 2)
        oi_usd = round_or_none(finite_or_none(d_series[-1].get("oi_usd")), 2)
        deriv_time = d_series[-1].get("time")

    return {
        "funding": funding,
        "liquidations_24h": {
            "long_liq_24h_usd": liq_24h_usd,
            "futures_volume_24h_usd": vol_24h_usd,
            "futures_oi_usd": oi_usd,
            "as_of_utc": deriv_time,
            "source": "data/derivatives.json (Coinalyze 24h window)",
        },
    }


def run_bottom_watch(
    *,
    cli_mvrv: float | None = None,
    config_path: Path = DEFAULT_CONFIG_PATH,
    output_path: Path = OUTPUT_PATH,
) -> dict[str, Any]:
    """Collect bottom-watch indicators and atomically write bottom_watch.json."""
    now_dt = utc_now()
    now_ms = int(now_dt.timestamp() * 1000)
    fetched_at_utc = now_dt.strftime("%Y-%m-%dT%H:%M:%SZ")

    existing = load_json_safe(output_path)
    prev_signals = existing.get("signals") or {}
    prev_aux = existing.get("auxiliary") or {}

    session = requests.Session()
    session.headers.update({"User-Agent": USER_AGENT})

    errors: list[str] = []

    mvrv_sig = evaluate_mvrv_signal(
        session,
        prev_signals.get("mvrv_zscore"),
        cli_mvrv=cli_mvrv,
        config_path=config_path,
    )

    weekly_sig: dict[str, Any]
    rsi_sig: dict[str, Any]
    ma_filter: dict[str, Any]
    binance_endpoint = None

    try:
        weekly_candles, bn_url = fetch_binance_klines(session, "1w", 70)
        daily_candles, _ = fetch_binance_klines(session, "1d", 200)
        binance_endpoint = bn_url
        weekly_sig = build_weekly_metrics(weekly_candles, now_ms)
        rsi_sig, ma_filter = build_daily_and_rsi_metrics(daily_candles, weekly_candles, now_ms)
    except Exception as exc:
        errors.append(f"Binance klines failed: {exc}")
        weekly_sig = prev_signals.get("capitulation_weekly") or {
            "light": "unknown",
            "label": "周线数据暂缺",
            "latest_closed_week": None,
            "current_unclosed_week": None,
            "recent_weeks": [],
        }
        rsi_sig = prev_signals.get("rsi_divergence") or {
            "light": "unknown",
            "label": "RSI 数据暂缺",
            "daily_rsi14": None,
            "weekly_rsi14": None,
            "daily_divergence": {"detected": False},
            "weekly_divergence": {"detected": False},
        }
        ma_filter = prev_aux.get("ma_filter") or {
            "spot_close_usd": None,
            "ema21_usd": None,
            "ma50_usd": None,
            "status": "unknown",
            "label": "均线数据暂缺",
        }

    sentiment_aux = evaluate_funding_and_liq(session, prev_aux)

    lights = [mvrv_sig.get("light"), weekly_sig.get("light"), rsi_sig.get("light")]
    green_count = sum(1 for x in lights if x == "green")
    yellow_count = sum(1 for x in lights if x == "yellow")

    if green_count >= 3:
        stage_label = "3/3 触发核心建仓区间"
    elif green_count == 2:
        stage_label = "2/3 准备分批"
    elif green_count == 1:
        stage_label = "1/3 进入关注"
    else:
        stage_label = "0/3 观望"

    output = {
        "schema_version": 1,
        "generated_at_utc": fetched_at_utc,
        "status": "ok" if not errors else "partial_or_fallback",
        "errors": errors,
        "binance_endpoint": binance_endpoint,
        "mvrv_z_score": mvrv_sig.get("effective_value"),
        "resonance": {
            "green_count": green_count,
            "yellow_count": yellow_count,
            "total": 3,
            "stage_label": stage_label,
        },
        "signals": {
            "mvrv_zscore": mvrv_sig,
            "capitulation_weekly": weekly_sig,
            "rsi_divergence": rsi_sig,
        },
        "auxiliary": {
            "ma_filter": ma_filter,
            "funding": sentiment_aux["funding"],
            "liquidations_24h": sentiment_aux["liquidations_24h"],
        },
    }

    size_bytes = save_json_atomic(output_path, output)
    print(
        f"[BottomWatch] generated_at_utc={fetched_at_utc} mvrv_z_score={output['mvrv_z_score']} "
        f"stage={stage_label} green={green_count}/3 yellow={yellow_count} size={size_bytes}B"
    )
    return output


def parse_args() -> argparse.Namespace:
    """Parse CLI arguments."""
    parser = argparse.ArgumentParser(description="Update BTC Bottom & Spot Accumulation Watch data.")
    parser.add_argument(
        "--mvrv",
        type=float,
        default=None,
        help="Optional MVRV Z-Score manual override for this run (overrides config file).",
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=DEFAULT_CONFIG_PATH,
        help="Path to bottom_watch_config.json (default: data/bottom_watch_config.json).",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=OUTPUT_PATH,
        help="Path to output JSON file (default: data/bottom_watch.json).",
    )
    return parser.parse_args()


if __name__ == "__main__":
    args = parse_args()
    cli_val = finite_or_none(args.mvrv)
    if args.mvrv is not None and cli_val is None:
        raise ValueError("--mvrv must be a finite number")
    run_bottom_watch(
        cli_mvrv=cli_val,
        config_path=args.config,
        output_path=args.output,
    )
