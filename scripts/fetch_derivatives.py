"""Coinalyze BTC derivatives (Price, Open Interest, Volume, Long Liquidations) collector.

Collects 1-hour UTC-aligned BTC futures/perpetual market data via the Coinalyze API v1:
- Discovers supported exchanges via GET /v1/exchanges
- Discovers active BTC futures & perpetual markets via GET /v1/future-markets (excluding spot)
- Fetches 1h Open Interest History (convert_to_usd=true)
- Fetches 1h OHLCV History (Price + Futures Volume converted to both USD and BTC)
- Fetches 1h Liquidation History (convert_to_usd=true, strictly `l` = Long Liquidations only)

Authentication:
- Reads COINALYZE_API from environment variables (never hardcoded, never logged)
- Passes API key exclusively via HTTP request header (`api_key`)

Writes deduplicated hourly records (retaining up to 60 days) to data/derivatives.json.
Preserves prior valid records on missing key or upstream errors; never fabricates data.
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

COINALYZE_BASE_URL = "https://api.coinalyze.net/v1"
REQUEST_TIMEOUT_SEC = float(os.getenv("DERIVATIVES_TIMEOUT_SEC", "20"))
REQUEST_DELAY_SEC = float(os.getenv("COINALYZE_REQUEST_DELAY_SEC", "1.6"))
MAX_RETRIES = int(os.getenv("DERIVATIVES_MAX_RETRIES", "5"))
LOOKBACK_DAYS = int(os.getenv("DERIVATIVES_LOOKBACK_DAYS", "30"))
RETENTION_HOURS = int(os.getenv("DERIVATIVES_RETENTION_HOURS", str(60 * 24)))
MAX_SYMBOLS = int(os.getenv("COINALYZE_MAX_SYMBOLS", "40"))
BATCH_SIZE = 20  # Coinalyze API limit: max 20 symbols per historical request

ALLOWED_QUOTES = {"USD", "USDT", "USDC", "FDUSD", "BUSD"}
PREFERRED_EXCHANGE_ORDER = [
    "binance",
    "bybit",
    "okx",
    "deribit",
    "gate",
    "bitget",
    "hyperliquid",
    "bitmex",
    "htx",
    "kraken",
    "bitfinex",
    "coinbase",
    "dydx",
    "woox",
    "phemex",
]
RETRYABLE_CODES = {429, 500, 502, 503, 504}
AUTH_ERROR_CODES = {401, 403}


class AuthError(RuntimeError):
    """Raised when Coinalyze API rejects credentials (401/403) or key is missing."""

    def __init__(self, status_code: int | None, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code


class UpstreamRequestError(RuntimeError):
    """Raised when a Coinalyze request fails after retries."""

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


def compute_coverage_days(rows: list[dict[str, Any]], field: str) -> float:
    """Compute span in days covered by non-null values of a series field."""
    non_null_ts = [int(r["ts"]) for r in rows if safe_float(r.get(field)) is not None]
    if not non_null_ts:
        return 0.0
    span_hours = (max(non_null_ts) - min(non_null_ts)) / 3600.0 + 1.0
    return round(span_hours / 24.0, 2)


def normalize_exchange_slug(name: str, code: str) -> str:
    """Normalize Coinalyze exchange name/code into a clean lowercase identifier."""
    raw = (name or code or "").strip().lower()
    if "binance" in raw:
        return "binance"
    if "bybit" in raw:
        return "bybit"
    if "okx" in raw or "okex" in raw:
        return "okx"
    if "deribit" in raw:
        return "deribit"
    if "gate" in raw:
        return "gate"
    if "bitget" in raw:
        return "bitget"
    if "hyperliquid" in raw:
        return "hyperliquid"
    if "bitmex" in raw:
        return "bitmex"
    if "huobi" in raw or "htx" in raw:
        return "htx"
    if "kraken" in raw:
        return "kraken"
    if "bitfinex" in raw:
        return "bitfinex"
    if "coinbase" in raw:
        return "coinbase"
    if "dydx" in raw:
        return "dydx"
    if "woox" in raw or "woo" in raw:
        return "woox"
    if "phemex" in raw:
        return "phemex"
    cleaned = "".join(ch if ch.isalnum() else "_" for ch in raw).strip("_")
    return cleaned or (code or "unknown").lower()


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


def preserve_prior_snapshot(
    prior_data: dict[str, Any],
    now_iso: str,
    errors: list[str],
) -> dict[str, Any]:
    """Return prior snapshot untouched except updated diagnostic metadata."""
    preserved = dict(prior_data)
    meta = dict(preserved.get("metadata") or {})
    meta["generated_at_utc"] = now_iso
    meta["status"] = "degraded_preserved"
    meta["errors"] = errors
    preserved["metadata"] = meta
    return preserved


def atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    """Write JSON atomically via temp file replacement."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(".json.tmp")
    with tmp_path.open("w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False, separators=(",", ":"))
    tmp_path.replace(path)


class CoinalyzeClient:
    """Rate-limit-aware HTTP client for Coinalyze API v1."""

    def __init__(
        self,
        api_key: str,
        session: requests.Session | None = None,
        base_url: str = COINALYZE_BASE_URL,
        request_delay_sec: float = REQUEST_DELAY_SEC,
        timeout_sec: float = REQUEST_TIMEOUT_SEC,
        max_retries: int = MAX_RETRIES,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.session = session or requests.Session()
        self.request_delay_sec = max(0.0, request_delay_sec)
        self.timeout_sec = timeout_sec
        self.max_retries = max_retries
        self._last_request_ts = 0.0
        self._headers = {
            "api_key": api_key,
            "Accept": "application/json",
            "User-Agent": "btc-monitor-derivatives/2.0 (+https://github.com/fabaoin/btc-monitor)",
        }

    def get(self, endpoint: str, params: dict[str, Any] | None = None) -> Any:
        """Execute GET request against Coinalyze endpoint with polite pacing and retries."""
        url = f"{self.base_url}{endpoint}"
        last_exc: Exception | None = None

        for attempt in range(self.max_retries):
            if self.request_delay_sec > 0 and self._last_request_ts > 0:
                elapsed = time.monotonic() - self._last_request_ts
                if elapsed < self.request_delay_sec:
                    time.sleep(self.request_delay_sec - elapsed)

            self._last_request_ts = time.monotonic()
            try:
                resp = self.session.get(
                    url,
                    params=params,
                    headers=self._headers,
                    timeout=self.timeout_sec,
                )
            except (requests.Timeout, requests.ConnectionError, requests.RequestException) as exc:
                last_exc = UpstreamRequestError(f"{type(exc).__name__} on {endpoint}")
                if attempt + 1 < self.max_retries:
                    time.sleep(min(15.0, 1.5 * (2 ** attempt)))
                    continue
                raise last_exc from exc

            if resp.status_code in AUTH_ERROR_CODES:
                raise AuthError(resp.status_code, f"HTTP {resp.status_code} authentication failed on {endpoint}")

            if resp.status_code in RETRYABLE_CODES:
                snippet = (resp.text or "")[:140].replace("\n", " ")
                last_exc = UpstreamRequestError(
                    f"HTTP {resp.status_code} on {endpoint}: {snippet}",
                    status_code=resp.status_code,
                )
                if attempt + 1 < self.max_retries:
                    retry_after = safe_float(resp.headers.get("Retry-After"))
                    if resp.status_code == 429:
                        delay = min(65.0, (retry_after + 0.5) if retry_after and retry_after > 0 else min(32.0, 3.0 * (2 ** attempt)))
                    else:
                        delay = min(20.0, 1.5 * (2 ** attempt))
                    print(f"  [Coinalyze] {endpoint} HTTP {resp.status_code}; retrying in {delay:.1f}s (attempt {attempt + 1}/{self.max_retries})")
                    time.sleep(delay)
                    continue
                raise last_exc

            if resp.status_code != 200:
                snippet = (resp.text or "")[:160].replace("\n", " ")
                raise UpstreamRequestError(
                    f"HTTP {resp.status_code} on {endpoint}: {snippet}",
                    status_code=resp.status_code,
                )

            try:
                return resp.json()
            except ValueError as exc:
                raise UpstreamRequestError(f"Invalid JSON on {endpoint}: {exc}") from exc

        raise last_exc or UpstreamRequestError(f"Exhausted retries on {endpoint}")


def is_active_btc_future(mkt: dict[str, Any], now_ms: int) -> bool:
    """Return True if market metadata describes an active BTC futures/perpetual contract."""
    if not isinstance(mkt, dict):
        return False
    base = str(mkt.get("base_asset") or "").upper().strip()
    quote = str(mkt.get("quote_asset") or "").upper().strip()
    if base != "BTC" or quote not in ALLOWED_QUOTES:
        return False
    if mkt.get("has_ohlcv_data") is False:
        return False
    if mkt.get("is_perpetual") is True:
        return True
    expire_raw = safe_float(mkt.get("expire_at"))
    if expire_raw is not None and expire_raw > 0:
        expire_ms = int(expire_raw * 1000) if expire_raw < 1e12 else int(expire_raw)
        return expire_ms > now_ms
    return False


def market_sort_key(mkt: dict[str, Any], ex_slug_map: dict[str, str]) -> tuple[int, int, int, str]:
    """Rank perpetuals and major exchanges/quotes first when capping symbol list."""
    ex_code = str(mkt.get("exchange") or "")
    slug = ex_slug_map.get(ex_code, ex_code.lower())
    ex_rank = PREFERRED_EXCHANGE_ORDER.index(slug) if slug in PREFERRED_EXCHANGE_ORDER else len(PREFERRED_EXCHANGE_ORDER)
    perp_rank = 0 if mkt.get("is_perpetual") else 1
    quote = str(mkt.get("quote_asset") or "").upper()
    quote_priority = {"USDT": 0, "USD": 1, "USDC": 2, "FDUSD": 3, "BUSD": 4}
    return (perp_rank, ex_rank, quote_priority.get(quote, 9), str(mkt.get("symbol") or ""))


def chunk_list(items: list[Any], size: int) -> list[list[Any]]:
    """Split list into fixed-size chunks."""
    return [items[i : i + size] for i in range(0, len(items), size)]


def parse_market_history(
    client: CoinalyzeClient,
    markets: list[dict[str, Any]],
    ex_slug_map: dict[str, str],
    from_s: int,
    to_s: int,
) -> dict[str, Any]:
    """Fetch 1h OI, OHLCV, and Long Liquidations across discovered BTC futures markets."""
    sym_meta: dict[str, dict[str, Any]] = {}
    symbols: list[str] = []
    for mkt in markets:
        sym = str(mkt.get("symbol") or "").strip()
        if not sym or sym in sym_meta:
            continue
        ex_code = str(mkt.get("exchange") or "").strip()
        slug = ex_slug_map.get(ex_code, normalize_exchange_slug("", ex_code))
        denom = str(mkt.get("oi_lq_vol_denominated_in") or "").upper().strip()
        quote = str(mkt.get("quote_asset") or "").upper().strip()
        is_perp = bool(mkt.get("is_perpetual"))
        sym_meta[sym] = {
            "symbol": sym,
            "exchange_code": ex_code,
            "exchange": slug,
            "quote": quote,
            "is_perpetual": is_perp,
            "denom": denom,
        }
        symbols.append(sym)

    # Per (ts, symbol) storage to avoid any double counting and allow clean conversion
    ohlcv_by_ts_sym: dict[int, dict[str, dict[str, Any]]] = {}
    oi_by_ts_sym: dict[int, dict[str, float]] = {}
    liq_by_ts_sym: dict[int, dict[str, float]] = {}

    batches = chunk_list(symbols, BATCH_SIZE)
    endpoint_errors: list[str] = []
    oi_points = 0
    ohlcv_points = 0
    liq_points = 0
    sample_oi: dict[str, Any] | None = None
    sample_ohlcv: dict[str, Any] | None = None
    sample_liq: dict[str, Any] | None = None

    for b_idx, batch in enumerate(batches, start=1):
        sym_param = ",".join(batch)
        base_params = {
            "symbols": sym_param,
            "interval": "1hour",
            "from": str(from_s),
            "to": str(to_s),
        }

        # 1. Open Interest History (converted to USD)
        try:
            oi_resp = client.get(
                "/open-interest-history",
                params={**base_params, "convert_to_usd": "true"},
            )
            if isinstance(oi_resp, list):
                for entry in oi_resp:
                    sym = str(entry.get("symbol") or "")
                    if sym not in sym_meta:
                        continue
                    for item in entry.get("history") or []:
                        t_raw = safe_float(item.get("t"))
                        if t_raw is None:
                            continue
                        ts = hour_floor_s(t_raw)
                        val = safe_float(item.get("c"))
                        if val is None:
                            val = safe_float(item.get("o")) or safe_float(item.get("h")) or safe_float(item.get("l"))
                        if val is None or val < 0:
                            continue
                        oi_by_ts_sym.setdefault(ts, {})[sym] = val
                        oi_points += 1
                        if sample_oi is None and val > 0:
                            sample_oi = {"symbol": sym, "ts": ts, "c": val}
        except AuthError:
            raise
        except Exception as exc:
            endpoint_errors.append(f"open-interest-history batch {b_idx}: {exc}")

        # 2. OHLCV History (Price & Futures Volume)
        try:
            ohlcv_resp = client.get("/ohlcv-history", params=base_params)
            if isinstance(ohlcv_resp, list):
                for entry in ohlcv_resp:
                    sym = str(entry.get("symbol") or "")
                    if sym not in sym_meta:
                        continue
                    for item in entry.get("history") or []:
                        t_raw = safe_float(item.get("t"))
                        if t_raw is None:
                            continue
                        ts = hour_floor_s(t_raw)
                        close_px = safe_float(item.get("c"))
                        vol_raw = safe_float(item.get("v"))
                        ohlcv_by_ts_sym.setdefault(ts, {})[sym] = {
                            "close": close_px,
                            "vol_raw": vol_raw,
                        }
                        ohlcv_points += 1
                        if sample_ohlcv is None and close_px and vol_raw and vol_raw > 0:
                            sample_ohlcv = {
                                "symbol": sym,
                                "denom": sym_meta[sym]["denom"],
                                "ts": ts,
                                "c": close_px,
                                "v": vol_raw,
                            }
        except AuthError:
            raise
        except Exception as exc:
            endpoint_errors.append(f"ohlcv-history batch {b_idx}: {exc}")

        # 3. Liquidation History (convert_to_usd=true; STRICTLY `l` = long liquidations ONLY)
        try:
            liq_resp = client.get(
                "/liquidation-history",
                params={**base_params, "convert_to_usd": "true"},
            )
            if isinstance(liq_resp, list):
                for entry in liq_resp:
                    sym = str(entry.get("symbol") or "")
                    if sym not in sym_meta:
                        continue
                    for item in entry.get("history") or []:
                        t_raw = safe_float(item.get("t"))
                        if t_raw is None:
                            continue
                        ts = hour_floor_s(t_raw)
                        long_liq = safe_float(item.get("l"))
                        if long_liq is None or long_liq < 0:
                            continue
                        liq_by_ts_sym.setdefault(ts, {})[sym] = long_liq
                        liq_points += 1
                        if sample_liq is None and long_liq > 0:
                            sample_liq = {
                                "symbol": sym,
                                "ts": ts,
                                "l": long_liq,
                                "s_ignored": safe_float(item.get("s")),
                            }
        except AuthError:
            raise
        except Exception as exc:
            endpoint_errors.append(f"liquidation-history batch {b_idx}: {exc}")

    # Collect all timestamps across endpoints
    all_ts = sorted(set(ohlcv_by_ts_sym.keys()) | set(oi_by_ts_sym.keys()) | set(liq_by_ts_sym.keys()))

    # First pass: compute fallback market price per timestamp
    fallback_px_by_ts: dict[int, float] = {}
    for ts in all_ts:
        px_map = ohlcv_by_ts_sym.get(ts, {})
        chosen_px: float | None = None
        for ex_pref in PREFERRED_EXCHANGE_ORDER:
            for sym, bar in px_map.items():
                meta = sym_meta[sym]
                if meta["exchange"] == ex_pref and meta["is_perpetual"]:
                    p = bar.get("close")
                    if p is not None and p > 0:
                        chosen_px = p
                        break
            if chosen_px is not None:
                break
        if chosen_px is None:
            for bar in px_map.values():
                p = bar.get("close")
                if p is not None and p > 0:
                    chosen_px = p
                    break
        if chosen_px is not None:
            fallback_px_by_ts[ts] = chosen_px

    # Second pass: assemble per-(ts, exchange) aggregated values
    hourly_exchanges: dict[int, dict[str, dict[str, float]]] = {}
    for ts in all_ts:
        ex_bucket: dict[str, dict[str, Any]] = {}
        ref_px = fallback_px_by_ts.get(ts)

        # OI
        for sym, oi_val in oi_by_ts_sym.get(ts, {}).items():
            slug = sym_meta[sym]["exchange"]
            b = ex_bucket.setdefault(slug, {})
            b["oi_usd"] = b.get("oi_usd", 0.0) + oi_val

        # OHLCV (Price + Futures Volume)
        for sym, bar in ohlcv_by_ts_sym.get(ts, {}).items():
            meta = sym_meta[sym]
            slug = meta["exchange"]
            b = ex_bucket.setdefault(slug, {})
            close_px = bar.get("close")
            vol_raw = bar.get("vol_raw")

            # Keep representative price per exchange (prefer USDT/USD perp)
            if close_px is not None and close_px > 0:
                rank_new = (0 if meta["is_perpetual"] else 1, 0 if meta["quote"] == "USDT" else 1)
                rank_old = b.get("_px_rank")
                if rank_old is None or rank_new < rank_old:
                    b["price"] = close_px
                    b["_px_rank"] = rank_new

            if vol_raw is not None and vol_raw >= 0:
                px_for_conv = close_px if (close_px is not None and close_px > 0) else ref_px
                denom = meta["denom"]
                if denom == "QUOTE_ASSET":
                    vol_usd = vol_raw
                elif denom == "BASE_ASSET" or not denom:
                    if px_for_conv is not None and px_for_conv > 0:
                        vol_usd = vol_raw * px_for_conv
                    else:
                        vol_usd = None
                else:
                    # Explicit asset symbol fallback: USD* means quote USD notional; BTC means base asset
                    if denom in ALLOWED_QUOTES:
                        vol_usd = vol_raw
                    elif px_for_conv is not None and px_for_conv > 0:
                        vol_usd = vol_raw * px_for_conv
                    else:
                        vol_usd = None

                if vol_usd is not None and vol_usd >= 0:
                    b["volume_usd"] = b.get("volume_usd", 0.0) + vol_usd

        # Long Liquidations (already convert_to_usd=true, strictly `l`)
        for sym, liq_val in liq_by_ts_sym.get(ts, {}).items():
            slug = sym_meta[sym]["exchange"]
            b = ex_bucket.setdefault(slug, {})
            b["long_liq_usd"] = b.get("long_liq_usd", 0.0) + liq_val

        clean_ex: dict[str, dict[str, float]] = {}
        for slug, vals in ex_bucket.items():
            vals.pop("_px_rank", None)
            rounded = {k: round(v, 2) for k, v in vals.items() if isinstance(v, (int, float)) and math.isfinite(v)}
            if rounded:
                clean_ex[slug] = rounded
        if clean_ex:
            hourly_exchanges[ts] = clean_ex

    return {
        "hourly_exchanges": hourly_exchanges,
        "symbols": symbols,
        "sym_meta": sym_meta,
        "counts": {
            "oi_points": oi_points,
            "ohlcv_points": ohlcv_points,
            "liq_points": liq_points,
            "hours": len(hourly_exchanges),
        },
        "samples": {
            "oi": sample_oi,
            "ohlcv": sample_ohlcv,
            "liq": sample_liq,
        },
        "errors": endpoint_errors,
    }


def build_coinalyze_payload(
    fetched: dict[str, Any],
    prior_data: dict[str, Any] | None,
    now_iso: str,
) -> dict[str, Any]:
    """Build derivatives.json payload from Coinalyze fetch + safe incremental merge."""
    new_hours: dict[int, dict[str, dict[str, float]]] = fetched.get("hourly_exchanges", {})
    if not new_hours:
        if prior_data:
            return preserve_prior_snapshot(
                prior_data,
                now_iso,
                fetched.get("errors") or ["Coinalyze returned 0 hourly rows"],
            )
        raise RuntimeError("Coinalyze returned 0 hourly rows and no prior derivatives.json exists.")

    merged_hours: dict[int, dict[str, dict[str, float]]] = {}
    prior_is_coinalyze = bool(
        prior_data and (prior_data.get("metadata") or {}).get("data_source") == "coinalyze"
    )
    if prior_is_coinalyze and prior_data:
        for row in prior_data.get("series", []):
            ts_raw = row.get("ts")
            if ts_raw is None:
                continue
            ts = hour_floor_s(int(ts_raw))
            exs: dict[str, dict[str, float]] = {}
            for ex_name, ex_vals in (row.get("exchanges") or {}).items():
                if not isinstance(ex_vals, dict):
                    continue
                clean_vals: dict[str, float] = {}
                for k, v in ex_vals.items():
                    f = safe_float(v)
                    if f is not None and f >= 0:
                        clean_vals[k] = round(f, 2)
                if clean_vals:
                    exs[ex_name] = clean_vals
            if exs:
                merged_hours[ts] = exs

    # Merge new Coinalyze hourly records on top of Coinalyze history
    for ts, new_exs in new_hours.items():
        slot = merged_hours.setdefault(ts, {})
        for ex_name, vals in new_exs.items():
            prev_ex = slot.get(ex_name, {})
            merged_ex = dict(prev_ex)
            for k, v in vals.items():
                f = safe_float(v)
                if f is None or f < 0:
                    continue
                if k == "long_liq_usd":
                    prev_liq = safe_float(prev_ex.get("long_liq_usd"))
                    if f > 0 or prev_liq is None or prev_liq == 0:
                        merged_ex[k] = round(f, 2)
                else:
                    merged_ex[k] = round(f, 2)
            slot[ex_name] = merged_ex

    sorted_ts = sorted(merged_hours.keys())
    if len(sorted_ts) > RETENTION_HOURS:
        sorted_ts = sorted_ts[-RETENTION_HOURS:]

    series: list[dict[str, Any]] = []
    for ts in sorted_ts:
        exs = merged_hours[ts]

        # Price selection following preferred major exchange order
        btc_price: float | None = None
        for ex_pref in PREFERRED_EXCHANGE_ORDER:
            p = safe_float((exs.get(ex_pref) or {}).get("price"))
            if p is not None and p > 0:
                btc_price = round(p, 2)
                break
        if btc_price is None:
            for ex_vals in exs.values():
                p = safe_float(ex_vals.get("price"))
                if p is not None and p > 0:
                    btc_price = round(p, 2)
                    break

        oi_vals = [
            v for ex_vals in exs.values()
            for v in [safe_float(ex_vals.get("oi_usd"))]
            if v is not None and v >= 0
        ]
        oi_usd = round(sum(oi_vals), 2) if oi_vals else None
        oi_btc = round(oi_usd / btc_price, 4) if (oi_usd is not None and btc_price and btc_price > 0) else None

        vol_vals = [
            v for ex_vals in exs.values()
            for v in [safe_float(ex_vals.get("volume_usd"))]
            if v is not None and v >= 0
        ]
        volume_usd = round(sum(vol_vals), 2) if vol_vals else None
        volume_btc = round(volume_usd / btc_price, 4) if (volume_usd is not None and btc_price and btc_price > 0) else None

        liq_vals = [
            v for ex_vals in exs.values()
            for v in [safe_float(ex_vals.get("long_liq_usd"))]
            if v is not None and v >= 0
        ]
        long_liq_usd = round(sum(liq_vals), 2) if liq_vals else None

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

    # Order covered exchanges nicely
    all_seen_exchanges = sorted(
        {ex for r in series for ex in r["exchanges"].keys()},
        key=lambda x: (PREFERRED_EXCHANGE_ORDER.index(x) if x in PREFERRED_EXCHANGE_ORDER else len(PREFERRED_EXCHANGE_ORDER), x),
    )

    covered_price = [
        ex for ex in all_seen_exchanges
        if any(safe_float((r["exchanges"].get(ex) or {}).get("price")) is not None for r in series)
    ]
    covered_oi = [
        ex for ex in all_seen_exchanges
        if any(safe_float((r["exchanges"].get(ex) or {}).get("oi_usd")) is not None for r in series)
    ]
    covered_vol = [
        ex for ex in all_seen_exchanges
        if any(safe_float((r["exchanges"].get(ex) or {}).get("volume_usd")) is not None for r in series)
    ]
    covered_liq = [
        ex for ex in all_seen_exchanges
        if any(safe_float((r["exchanges"].get(ex) or {}).get("long_liq_usd")) is not None for r in series)
    ]

    price_days = compute_coverage_days(series, "btc_price")
    oi_days = compute_coverage_days(series, "oi_usd")
    vol_days = compute_coverage_days(series, "volume_usd")
    liq_days = compute_coverage_days(series, "long_liq_usd")

    latest_row = series[-1] if series else {}
    ex_summary = {}
    for ex in all_seen_exchanges:
        ex_rows = [r["exchanges"][ex] for r in series if ex in r["exchanges"]]
        ex_summary[ex] = {
            "status": "ok",
            "continuous_oi": any("oi_usd" in v for v in ex_rows),
            "has_volume": any("volume_usd" in v for v in ex_rows),
            "has_price": any("price" in v for v in ex_rows),
            "has_long_liq": any("long_liq_usd" in v for v in ex_rows),
            "hours_collected": len(ex_rows),
        }

    errors = list(fetched.get("errors") or [])
    symbols = list(fetched.get("symbols") or [])

    metadata = {
        "schema_version": 2,
        "data_source": "coinalyze",
        "generated_at_utc": now_iso,
        "last_success_utc": now_iso,
        "status": "ok" if not errors else "partial_ok",
        "granularity": "1h",
        "points_count": len(series),
        "retention_hours_max": RETENTION_HOURS,
        "symbols_count": len(symbols),
        "symbols_sample": symbols[:12],
        "covered_exchanges": {
            "price": covered_price,
            "oi_continuous": covered_oi,
            "oi_snapshot": covered_oi,
            "volume": covered_vol,
            "long_liquidations": covered_liq,
        },
        "coverage_days": {
            "price": price_days,
            "oi": oi_days,
            "volume": vol_days,
            "long_liquidations": liq_days,
        },
        "oi_aggregation_note": (
            f"Coinalyze aggregated BTC futures OI across {len(covered_oi)} exchanges "
            f"({', '.join(x.upper() for x in covered_oi)})."
        ),
        "liquidation_note": (
            f"Coinalyze Long Liquidations only (`l` field, USD, excludes short liquidations & normal volume) "
            f"covering {liq_days:.2f}d across {len(covered_liq)} exchanges; accumulates hourly going forward."
        ),
        "latest_snapshot": {
            "time": latest_row.get("time"),
            "btc_price": latest_row.get("btc_price"),
            "oi_usd": latest_row.get("oi_usd"),
            "oi_btc": latest_row.get("oi_btc"),
            "volume_usd": latest_row.get("volume_usd"),
            "volume_btc": latest_row.get("volume_btc"),
            "long_liq_usd": latest_row.get("long_liq_usd"),
        },
        "exchanges": ex_summary,
        "errors": errors,
    }

    return {
        "metadata": metadata,
        "series": series,
    }


def collect_via_coinalyze(
    api_key: str,
    now_s: int,
    prior: dict[str, Any] | None,
    session: requests.Session | None = None,
) -> dict[str, Any]:
    """Run full Coinalyze discovery + batch historical fetch."""
    now_iso = utc_now_iso()
    client = CoinalyzeClient(api_key=api_key, session=session)

    # 1. Exchange directory
    ex_resp = client.get("/exchanges")
    ex_slug_map: dict[str, str] = {}
    if isinstance(ex_resp, list):
        for ex in ex_resp:
            if not isinstance(ex, dict):
                continue
            code = str(ex.get("code") or "").strip()
            name = str(ex.get("name") or "").strip()
            if code:
                ex_slug_map[code] = normalize_exchange_slug(name, code)
    print(f"[COINALYZE] Discovered {len(ex_slug_map)} exchanges from /exchanges")

    # 2. Active BTC Futures / Perpetuals discovery
    mkt_resp = client.get("/future-markets")
    if not isinstance(mkt_resp, list):
        raise UpstreamRequestError("Unexpected response format from /future-markets")

    now_ms = now_s * 1000
    btc_markets = [m for m in mkt_resp if is_active_btc_future(m, now_ms)]
    btc_markets.sort(key=lambda m: market_sort_key(m, ex_slug_map))

    if not btc_markets:
        raise UpstreamRequestError("No active BTC futures markets found in /future-markets")

    selected_markets = btc_markets[:MAX_SYMBOLS]
    selected_exchanges = sorted({
        ex_slug_map.get(str(m.get("exchange") or ""), normalize_exchange_slug("", str(m.get("exchange") or "")))
        for m in selected_markets
    })
    print(
        f"[COINALYZE] Active BTC futures: total={len(btc_markets)}, selected={len(selected_markets)} "
        f"across {len(selected_exchanges)} exchanges: {', '.join(x.upper() for x in selected_exchanges)}"
    )

    # 3. Historical 1h data for last LOOKBACK_DAYS
    to_s = hour_floor_s(now_s)
    from_s = to_s - LOOKBACK_DAYS * 86400
    fetched = parse_market_history(client, selected_markets, ex_slug_map, from_s=from_s, to_s=to_s)
    counts = fetched["counts"]
    samples = fetched["samples"]
    print(
        f"[COINALYZE] Fetched hours={counts['hours']} | "
        f"OI pts={counts['oi_points']} | OHLCV pts={counts['ohlcv_points']} | Liq pts={counts['liq_points']}"
    )
    print(f"[COINALYZE] Sanitized samples: oi={samples['oi']} ohlcv={samples['ohlcv']} liq={samples['liq']}")
    for err in fetched.get("errors", []):
        print(f"  [WARN] {err}")

    return build_coinalyze_payload(fetched, prior, now_iso)


def main() -> int:
    OUTPUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    now_s = int(time.time())
    now_iso = utc_now_iso()
    prior = load_existing(OUTPUT_PATH)

    api_key = (os.environ.get("COINALYZE_API") or "").strip()
    print(f"[COINALYZE] COINALYZE_API present={bool(api_key)} length={len(api_key)}")

    if not api_key:
        err_msg = "COINALYZE_API is missing or empty"
        print(f"[ERROR] {err_msg}")
        if prior:
            preserved = preserve_prior_snapshot(prior, now_iso, [err_msg])
            atomic_write_json(OUTPUT_PATH, preserved)
            print(f"[SAFE PRESERVE] Retained existing {OUTPUT_PATH} ({len(prior.get('series', []))} rows)")
            return 0
        print("[ERROR] No existing data/derivatives.json to preserve.")
        return 1

    try:
        payload = collect_via_coinalyze(api_key=api_key, now_s=now_s, prior=prior)
    except (AuthError, UpstreamRequestError, Exception) as exc:
        err_msg = f"Coinalyze collection failed: {exc}"
        print(f"[ERROR] {err_msg}")
        if prior:
            preserved = preserve_prior_snapshot(prior, now_iso, [err_msg])
            atomic_write_json(OUTPUT_PATH, preserved)
            print(f"[SAFE PRESERVE] Retained existing {OUTPUT_PATH} ({len(prior.get('series', []))} rows)")
            return 0
        print("[ERROR] No existing data/derivatives.json to preserve.")
        return 1

    atomic_write_json(OUTPUT_PATH, payload)
    meta = payload["metadata"]
    print(
        f"Saved {OUTPUT_PATH} ({OUTPUT_PATH.stat().st_size:,} bytes) | "
        f"points={meta['points_count']} | status={meta['status']} | "
        f"exchanges={len(meta['covered_exchanges']['oi_continuous'])} | "
        f"coverage_days={meta.get('coverage_days')}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
