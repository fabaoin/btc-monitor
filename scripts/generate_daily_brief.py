"""Generate a grounded daily BTC market AI brief using Gemini API (with rule fallback).

Reads local snapshot files (data/data.json, data/derivatives.json, data/urpd_daily.json,
data/urpd_history_backfill.json), deterministically computes exact market & URPD band
metrics in Python, then optionally calls Gemini API (`GEMINI_API_KEY`) to synthesize a
150-250 character Chinese summary.

Security & Fault-Tolerance:
- Reads GEMINI_API_KEY strictly from os.environ (never hardcoded or logged).
- Missing key, HTTP errors, 429 rate limits, or timeouts never crash the pipeline:
  preserves an existing same-day Gemini brief when appropriate or emits a deterministic
  rule-based Chinese summary computed strictly from the exact metrics.
"""

from __future__ import annotations

from bisect import bisect_left
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
from typing import Any

import requests

ROOT_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT_DIR / "data"
MARKET_DATA_PATH = DATA_DIR / "data.json"
DERIVATIVES_PATH = DATA_DIR / "derivatives.json"
URPD_DAILY_PATH = DATA_DIR / "urpd_daily.json"
URPD_HISTORY_PATH = DATA_DIR / "urpd_history_backfill.json"
OUTPUT_PATH = DATA_DIR / "daily_brief.json"

DEFAULT_MODEL_CANDIDATES = (
    "gemini-3.8-flash",
    "gemini-4-hydrogen",
)
GEMINI_ENDPOINT_TEMPLATE = (
    "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
)
URPD_METHODOLOGY_NOTE = "普通 URPD（非实体调整口径）"


def utc_now_iso() -> str:
    """Return current UTC timestamp in ISO-8601 format."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def load_json_safe(path: Path) -> dict[str, Any]:
    """Load JSON file as a dict, returning {} if missing or invalid."""
    if not path.exists():
        return {}
    try:
        with path.open("r", encoding="utf-8") as fh:
            obj = json.load(fh)
        return obj if isinstance(obj, dict) else {}
    except Exception as exc:
        print(f"[DailyBrief][WARN] Failed to read {path.name}: {exc}")
        return {}


def save_json_atomic(path: Path, payload: dict[str, Any]) -> int:
    """Atomically persist JSON without NaN/Infinity and return byte size."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(".json.tmp")
    with tmp_path.open("w", encoding="utf-8", newline="\n") as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=2, allow_nan=False)
        fh.write("\n")
    os.replace(tmp_path, path)
    return path.stat().st_size


def finite_or_none(val: Any) -> float | None:
    """Return finite float or None."""
    if val is None or isinstance(val, bool):
        return None
    try:
        f = float(val)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def find_closest_log_price_idx(log_prices: list[float], target_price: float) -> int:
    """Find index in ascending log10(prices) closest to log10(target_price)."""
    if not log_prices or target_price <= 0:
        return -1
    t = math.log10(target_price)
    idx = bisect_left(log_prices, t)
    if idx == 0:
        return 0
    if idx >= len(log_prices):
        return len(log_prices) - 1
    if abs(log_prices[idx - 1] - t) < abs(log_prices[idx] - t):
        return idx - 1
    return idx


def build_price_bands_10k() -> list[tuple[str, float, float]]:
    """Build standard $10k price bands matching frontend Chart G2."""
    bands: list[tuple[str, float, float]] = [("<$20k", 0.0, 20000.0)]
    for lo in range(20000, 100000, 10000):
        hi = lo + 10000
        bands.append((f"${lo // 1000}k–${hi // 1000}k", float(lo), float(hi)))
    bands.append((">$100k", 100000.0, float("inf")))
    return bands


def compute_urpd_band_metrics(urpd_daily: dict[str, Any], urpd_history: dict[str, Any]) -> dict[str, Any]:
    """Compute YTD $10k price-band URPD net gain/loss on the unified >=5,000 BTC grid."""
    result: dict[str, Any] = {
        "urpd_date": None,
        "urpd_base_date": None,
        "urpd_close_usd": None,
        "urpd_total_supply_btc": None,
        "urpd_top_gain_band": None,
        "urpd_top_gain_btc": None,
        "urpd_top_loss_band": None,
        "urpd_top_loss_btc": None,
        "urpd_methodology": URPD_METHODOLOGY_NOTE,
    }

    snapshots = urpd_daily.get("snapshots") if isinstance(urpd_daily, dict) else None
    if not isinstance(snapshots, dict) or not snapshots:
        return result

    snap_dates = sorted(snapshots.keys())
    latest_date = snap_dates[-1]
    latest_snap = snapshots[latest_date]
    result["urpd_date"] = latest_date
    result["urpd_close_usd"] = finite_or_none(latest_snap.get("close"))
    result["urpd_total_supply_btc"] = finite_or_none(latest_snap.get("total_supply"))

    h_dates = urpd_history.get("dates") if isinstance(urpd_history, dict) else None
    h_prices = urpd_history.get("prices") if isinstance(urpd_history, dict) else None
    h_supply = urpd_history.get("supply_btc") if isinstance(urpd_history, dict) else None
    if not (isinstance(h_dates, list) and isinstance(h_prices, list) and isinstance(h_supply, list) and h_dates and h_prices):
        return result

    ytd_start = f"{latest_date[:4]}-01-01"
    base_idx = next((i for i, d in enumerate(h_dates) if d >= ytd_start), 0)
    base_date = h_dates[base_idx]
    result["urpd_base_date"] = base_date

    # Obtain comparable >=5,000 BTC 610-price grid for latest_date (stitch if beyond history)
    date_to_idx = {d: i for i, d in enumerate(h_dates)}
    if latest_date in date_to_idx:
        curr_row = h_supply[date_to_idx[latest_date]]
    else:
        log_prices = [math.log10(p) for p in h_prices]
        min_valid_price = float(h_prices[0]) * 0.96
        accum = [0.0] * len(h_prices)
        for bucket in latest_snap.get("buckets") or []:
            if not isinstance(bucket, list) or len(bucket) < 2:
                continue
            pf = finite_or_none(bucket[0])
            sup = finite_or_none(bucket[1])
            if pf is None or sup is None or sup <= 0 or pf < min_valid_price:
                continue
            pi = find_closest_log_price_idx(log_prices, pf)
            if pi >= 0:
                accum[pi] += sup
        curr_row = [round(v, 4) if v >= 5000.0 else None for v in accum]

    base_row = h_supply[base_idx]
    bands = build_price_bands_10k()

    def aggregate_bands(row_vals: list[Any]) -> list[float | None]:
        sums = [0.0] * len(bands)
        counts = [0] * len(bands)
        for p_raw, s_raw in zip(h_prices, row_vals):
            pf = finite_or_none(p_raw)
            sup = finite_or_none(s_raw)
            if pf is None or sup is None:
                continue
            if pf >= 100000.0:
                bi = len(bands) - 1
            elif pf >= 20000.0:
                bi = min(len(bands) - 2, 1 + int((pf - 20000.0) // 10000.0))
            else:
                bi = 0
            sums[bi] += sup
            counts[bi] += 1
        return [sums[i] if counts[i] > 0 else None for i in range(len(bands))]

    base_agg = aggregate_bands(base_row)
    curr_agg = aggregate_bands(curr_row)

    top_gain_band: str | None = None
    top_gain_val: float | None = None
    top_loss_band: str | None = None
    top_loss_val: float | None = None

    for idx, (label, _, _) in enumerate(bands):
        b_val = base_agg[idx]
        c_val = curr_agg[idx]
        if b_val is None or c_val is None:
            continue
        delta = c_val - b_val
        if delta > 0 and (top_gain_val is None or delta > top_gain_val):
            top_gain_band = label
            top_gain_val = delta
        if delta < 0 and (top_loss_val is None or delta < top_loss_val):
            top_loss_band = label
            top_loss_val = delta

    result["urpd_top_gain_band"] = top_gain_band
    result["urpd_top_gain_btc"] = round(top_gain_val) if top_gain_val is not None else None
    result["urpd_top_loss_band"] = top_loss_band
    result["urpd_top_loss_btc"] = round(top_loss_val) if top_loss_val is not None else None
    return result


def collect_market_metrics() -> dict[str, Any]:
    """Deterministically gather and compute all core dashboard metrics."""
    market = load_json_safe(MARKET_DATA_PATH)
    deriv = load_json_safe(DERIVATIVES_PATH)
    urpd_daily = load_json_safe(URPD_DAILY_PATH)
    urpd_history = load_json_safe(URPD_HISTORY_PATH)

    metrics: dict[str, Any] = {
        "as_of_date": None,
        "btc_price_usd": None,
        "btc_change_24h_pct": None,
        "btc_price_date": None,
        "coinbase_premium_pct": None,
        "coinbase_premium_date": None,
        "spot_cvd_btc": None,
        "spot_cvd_daily_net_btc": None,
        "spot_cvd_source": None,
        "spot_cvd_date": None,
        "spot_cvd_baseline_date": None,
        "etf_net_flow_usd": None,
        "etf_date": None,
        "futures_oi_usd": None,
        "futures_oi_btc": None,
        "futures_oi_change_24h_pct": None,
        "futures_volume_24h_usd": None,
        "futures_long_liq_24h_usd": None,
        "futures_time_utc": None,
    }

    # 1. BTC Price & 24h change (Binance)
    bn = (market.get("btc_price") or {}).get("binance") or {}
    bn_daily = bn.get("daily") or []
    bn_hourly = bn.get("hourly") or []
    if bn_hourly:
        last_h = bn_hourly[-1]
        last_close = finite_or_none(last_h.get("close"))
        last_ms = finite_or_none(last_h.get("timestamp_ms"))
        metrics["btc_price_usd"] = round(last_close, 2) if last_close is not None else None
        metrics["btc_price_date"] = last_h.get("date")
        if last_close is not None and last_ms is not None:
            target_ms = last_ms - 86_400_000.0
            ref_h = min(
                bn_hourly,
                key=lambda r: abs((finite_or_none(r.get("timestamp_ms")) or last_ms) - target_ms),
            )
            ref_close = finite_or_none(ref_h.get("close"))
            if ref_close and ref_close > 0:
                metrics["btc_change_24h_pct"] = round(((last_close - ref_close) / ref_close) * 100.0, 2)
    elif bn_daily:
        last_d = bn_daily[-1]
        last_close = finite_or_none(last_d.get("close"))
        metrics["btc_price_usd"] = round(last_close, 2) if last_close is not None else None
        metrics["btc_price_date"] = last_d.get("date")
        if len(bn_daily) >= 2:
            prev_close = finite_or_none(bn_daily[-2].get("close"))
            if last_close is not None and prev_close and prev_close > 0:
                metrics["btc_change_24h_pct"] = round(((last_close - prev_close) / prev_close) * 100.0, 2)

    # 2. Coinbase Premium
    prem = market.get("coinbase_premium") or {}
    prem_valid_h = [r for r in (prem.get("hourly") or []) if finite_or_none(r.get("premium_pct")) is not None]
    prem_valid_d = [r for r in (prem.get("daily") or []) if finite_or_none(r.get("premium_pct")) is not None]
    if prem_valid_h:
        p = prem_valid_h[-1]
        metrics["coinbase_premium_pct"] = round(float(p["premium_pct"]), 4)
        metrics["coinbase_premium_date"] = p.get("date")
    elif prem_valid_d:
        p = prem_valid_d[-1]
        metrics["coinbase_premium_pct"] = round(float(p["premium_pct"]), 4)
        metrics["coinbase_premium_date"] = p.get("date")

    # 3. Spot CVD
    cvd = market.get("cvd") or {}
    cvd_state = cvd.get("state") or {}
    metrics["spot_cvd_baseline_date"] = cvd_state.get("baseline_date")
    cvd_daily = cvd.get("daily") or []
    cvd_hourly = cvd.get("hourly") or []
    latest_cvd = cvd_hourly[-1] if cvd_hourly else (cvd_daily[-1] if cvd_daily else None)
    if latest_cvd:
        cum = finite_or_none(latest_cvd.get("cumulative_cvd_btc"))
        metrics["spot_cvd_btc"] = round(cum, 2) if cum is not None else None
        metrics["spot_cvd_source"] = latest_cvd.get("source")
        metrics["spot_cvd_date"] = latest_cvd.get("date")
    if cvd_daily:
        net_d = finite_or_none(cvd_daily[-1].get("net_volume_btc"))
        metrics["spot_cvd_daily_net_btc"] = round(net_d, 2) if net_d is not None else None

    # 4. BTC Spot ETF Net Flows
    etf_daily = (market.get("etf_flows") or {}).get("daily") or []
    for row in reversed(etf_daily):
        val = finite_or_none(row.get("total_net_flow_usd"))
        if val is not None:
            metrics["etf_net_flow_usd"] = round(val, 2)
            metrics["etf_date"] = row.get("date")
            break

    # 5. Derivatives (Coinalyze 1h series)
    d_series = deriv.get("series") or []
    if d_series:
        last_s = d_series[-1]
        oi_usd = finite_or_none(last_s.get("oi_usd"))
        oi_btc = finite_or_none(last_s.get("oi_btc"))
        metrics["futures_oi_usd"] = round(oi_usd, 2) if oi_usd is not None else None
        metrics["futures_oi_btc"] = round(oi_btc, 2) if oi_btc is not None else None
        metrics["futures_time_utc"] = last_s.get("time")
        if oi_usd is not None and len(d_series) >= 25:
            prev_oi = finite_or_none(d_series[-25].get("oi_usd"))
            if prev_oi and prev_oi > 0:
                metrics["futures_oi_change_24h_pct"] = round(((oi_usd - prev_oi) / prev_oi) * 100.0, 2)
        recent_24 = d_series[-24:]
        vol_vals = [finite_or_none(r.get("volume_usd")) for r in recent_24]
        liq_vals = [finite_or_none(r.get("long_liq_usd")) for r in recent_24]
        if any(v is not None for v in vol_vals):
            metrics["futures_volume_24h_usd"] = round(sum(v for v in vol_vals if v is not None), 2)
        if any(v is not None for v in liq_vals):
            metrics["futures_long_liq_24h_usd"] = round(sum(v for v in liq_vals if v is not None), 2)

    # 6. URPD $10k price bands
    urpd_metrics = compute_urpd_band_metrics(urpd_daily, urpd_history)
    metrics.update(urpd_metrics)

    # Canonical as_of_date
    for cand in (metrics.get("btc_price_date"), metrics.get("urpd_date"), metrics.get("etf_date")):
        if cand:
            metrics["as_of_date"] = cand
            break

    return metrics


def fmt_compact_usd(val: float | None, signed: bool = True) -> str:
    """Format USD compactly for deterministic rule summary."""
    if val is None:
        return "缺失"
    sign = "+" if signed and val > 0 else ("-" if val < 0 else "")
    a = abs(val)
    if a >= 1e9:
        return f"{sign}${a / 1e9:.2f}B"
    if a >= 1e6:
        return f"{sign}${a / 1e6:.2f}M"
    if a >= 1e3:
        return f"{sign}${a / 1e3:.1f}K"
    return f"{sign}${a:,.0f}"


def build_rule_summary(metrics: dict[str, Any]) -> str:
    """Build deterministic 150-250 char Chinese summary strictly from computed metrics."""
    price = metrics.get("btc_price_usd")
    chg = metrics.get("btc_change_24h_pct")
    prem = metrics.get("coinbase_premium_pct")
    price_part = f"BTC现报${price:,.0f}" if price is not None else "BTC现价缺失"
    if chg is not None:
        price_part += f"（{'+' if chg > 0 else ''}{chg:.2f}%）"

    prem_part = (
        f"Coinbase溢价{'+' if prem > 0 else ''}{prem:.3f}%"
        if prem is not None
        else "Coinbase溢价缺失"
    )

    etf_usd = metrics.get("etf_net_flow_usd")
    etf_date = (metrics.get("etf_date") or "--")[-5:]
    etf_part = (
        f"ETF({etf_date})净{'流入' if etf_usd >= 0 else '流出'}{fmt_compact_usd(abs(etf_usd), signed=False)}"
        if etf_usd is not None
        else "ETF数据暂缺"
    )

    cvd_net = metrics.get("spot_cvd_daily_net_btc")
    cvd_part = (
        f"现货CVD日净额{'+' if cvd_net > 0 else ''}{cvd_net:,.0f} BTC"
        if cvd_net is not None
        else "现货CVD暂缺"
    )

    oi_usd = metrics.get("futures_oi_usd")
    oi_chg = metrics.get("futures_oi_change_24h_pct")
    liq_usd = metrics.get("futures_long_liq_24h_usd")
    deriv_part = f"合约OI {fmt_compact_usd(oi_usd, signed=False)}" if oi_usd is not None else "合约OI暂缺"
    if oi_chg is not None:
        deriv_part += f"({'+' if oi_chg > 0 else ''}{oi_chg:.2f}%)"
    if liq_usd is not None:
        deriv_part += f"，24h多头爆仓{fmt_compact_usd(liq_usd, signed=False)}"

    gain_band = metrics.get("urpd_top_gain_band")
    gain_btc = metrics.get("urpd_top_gain_btc")
    loss_band = metrics.get("urpd_top_loss_band")
    loss_btc = metrics.get("urpd_top_loss_btc")
    base_d = (metrics.get("urpd_base_date") or "--")[-5:]
    curr_d = (metrics.get("urpd_date") or "--")[-5:]
    if gain_band and loss_band and gain_btc is not None and loss_btc is not None:
        urpd_part = (
            f"普通URPD（非实体调整口径，{base_d}~{curr_d}）显示筹码自{loss_band}({loss_btc:,} BTC)"
            f"向{gain_band}(+{gain_btc:,} BTC)迁移"
        )
    else:
        urpd_part = "普通URPD（非实体调整口径）筹码区间分布待更新"

    return (
        f"{metrics.get('as_of_date') or '--'} {price_part}，{prem_part}。"
        f"{etf_part}，{cvd_part}；{deriv_part}。"
        f"{urpd_part}。"
    )


def call_gemini_brief(api_key: str, metrics: dict[str, Any]) -> tuple[str | None, str | None, str | None]:
    """Call Gemini generateContent API across model candidates; returns (text, model, error)."""
    env_model = (os.environ.get("GEMINI_MODEL") or "").strip()
    candidates: list[str] = []
    for m in [env_model, *DEFAULT_MODEL_CANDIDATES]:
        if m and m not in candidates:
            candidates.append(m)

    system_instruction = (
        "你是客观严谨的比特币市场微观结构分析助手。"
        "请严格依据提供的 JSON 指标数据，用中文撰写一段 150 至 250 字的盘面观察摘要。\n"
        "硬性约束：\n"
        "1. 严禁编造、估算或篡改任何数值、百分比或日期；缺失项（null）直接略过或说明缺失。\n"
        "2. 必须涵盖：最新价格与涨跌幅、URPD 筹码最大净增与净减区间（必须明确写出“普通 URPD 非实体调整口径”）、"
        "现货 ETF 最新净流入（注明实际数据日期）、现货 CVD 动向以及合约 OI / 24h 多头爆仓状态。\n"
        "3. 只输出一段纯文本，不要使用 Markdown 标题、列表或加粗符号；语气保持客观中立，不得给出买卖点位或投资建议。"
    )

    user_prompt = (
        "以下是今日已完成确定性计算的市场事实指标 JSON，请据此生成 150-250 字中文盘面摘要：\n"
        + json.dumps(metrics, ensure_ascii=False, indent=2)
    )

    base_gen_config = {
        "temperature": 0.2,
        "maxOutputTokens": 4096,
    }
    payload_with_thinking = {
        "systemInstruction": {"parts": [{"text": system_instruction}]},
        "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
        "generationConfig": {
            **base_gen_config,
            "thinkingConfig": {"thinkingLevel": "LOW"},
        },
    }
    payload_no_thinking_cfg = {
        "systemInstruction": {"parts": [{"text": system_instruction}]},
        "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
        "generationConfig": base_gen_config,
    }

    errors: list[str] = []
    headers = {
        "Content-Type": "application/json",
        "x-goog-api-key": api_key,
    }

    for model in candidates:
        url = GEMINI_ENDPOINT_TEMPLATE.format(model=model)
        try:
            resp = requests.post(url, headers=headers, json=payload_with_thinking, timeout=25.0)
            if resp.status_code == 400:
                resp = requests.post(url, headers=headers, json=payload_no_thinking_cfg, timeout=25.0)
            if resp.status_code != 200:
                body_preview = resp.text[:160].replace("\n", " ")
                errors.append(f"{model}: HTTP {resp.status_code} ({body_preview})")
                continue

            data = resp.json()
            cands = data.get("candidates") or []
            finish_reason = cands[0].get("finishReason") if cands else None
            parts = ((cands[0].get("content") or {}).get("parts") or []) if cands else []
            text = "".join(str(p.get("text") or "") for p in parts if not p.get("thought")).strip()
            text = " ".join(text.splitlines()).strip()

            if len(text) < 60 or len(text) > 450:
                errors.append(f"{model}: unexpected response length={len(text)} finishReason={finish_reason}")
                continue
            if "普通" not in text and "URPD" not in text.upper():
                text = text.rstrip("。") + "（注：基于普通 URPD 非实体调整口径，仅作数据观察）。"
            return text, model, None
        except Exception as exc:
            errors.append(f"{model}: {exc.__class__.__name__}: {exc}")

    return None, None, " | ".join(errors) if errors else "Unknown Gemini error"


def run_daily_brief() -> dict[str, Any]:
    """Compute metrics, call Gemini if key is configured, and persist data/daily_brief.json."""
    existing = load_json_safe(OUTPUT_PATH)
    metrics = collect_market_metrics()
    rule_summary = build_rule_summary(metrics)

    api_key = (os.environ.get("GEMINI_API_KEY") or "").strip()
    print(f"[DailyBrief] GEMINI_API_KEY present={bool(api_key)} len={len(api_key)}")

    now_iso = utc_now_iso()
    mode = "rule_fallback"
    model_used = "rule_engine"
    summary_zh = rule_summary
    status = "fallback_no_key"
    error_msg: str | None = "GEMINI_API_KEY is missing or empty" if not api_key else None

    if api_key:
        ai_text, ai_model, ai_err = call_gemini_brief(api_key, metrics)
        if ai_text and ai_model:
            mode = "gemini"
            model_used = ai_model
            summary_zh = ai_text
            status = "ok"
            error_msg = None
            print(f"[DailyBrief] Gemini succeeded via model={ai_model} chars={len(ai_text)}")
        else:
            status = "fallback_api_error"
            error_msg = ai_err
            print(f"[DailyBrief][WARN] Gemini failed ({ai_err}); checking existing/fallback.")
            if (
                existing.get("mode") == "gemini"
                and existing.get("as_of_date") == metrics.get("as_of_date")
                and isinstance(existing.get("summary_zh"), str)
                and len(existing["summary_zh"]) >= 60
            ):
                mode = "gemini_cached"
                model_used = str(existing.get("model") or "gemini")
                summary_zh = existing["summary_zh"]
    elif (
        existing.get("mode") == "gemini"
        and existing.get("as_of_date") == metrics.get("as_of_date")
        and isinstance(existing.get("summary_zh"), str)
        and len(existing["summary_zh"]) >= 60
    ):
        mode = "gemini_cached"
        model_used = str(existing.get("model") or "gemini")
        summary_zh = existing["summary_zh"]
        status = "preserved_same_day_gemini"

    output = {
        "schema_version": 1,
        "generated_at_utc": now_iso,
        "as_of_date": metrics.get("as_of_date"),
        "mode": mode,
        "model": model_used,
        "status": status,
        "fallback_reason": error_msg,
        "disclaimer": "基于确定性计算指标与普通 URPD（非实体调整口径）生成，仅作客观盘面观察，不构成投资建议。",
        "summary_zh": summary_zh,
        "metrics": metrics,
    }

    size_bytes = save_json_atomic(OUTPUT_PATH, output)
    print(f"[DailyBrief] Wrote {OUTPUT_PATH.name} ({size_bytes} bytes), mode={mode}, len={len(summary_zh)}")
    return output


if __name__ == "__main__":
    run_daily_brief()
