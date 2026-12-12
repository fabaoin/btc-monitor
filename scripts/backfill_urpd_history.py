"""One-time URPD (UTXO Realized Price Distribution) historical backfill collector.

Downloads CheckOnChain's ~65 MB Plotly HTML (`urpd_heatmap_supply_light.html`) with
HTTP Range resume & disk caching, extracts the historical price-bucket x date
supply distribution matrix (standard non-entity-adjusted URPD), validates completeness
and BTC supply sanity checks, and saves a compressed archive to:
    data/urpd_history_backfill.json.gz

Standalone one-time tool: does not touch existing Modules 1-6 or scheduled workflows.
"""

from __future__ import annotations

import argparse
import base64
from datetime import datetime, timezone
import gzip
import json
import math
from pathlib import Path
import re
import struct
import sys
import time
from typing import Any

import requests

ROOT_DIR = Path(__file__).resolve().parent.parent
DEFAULT_URL = (
    "https://charts-cdn.checkonchain.com/btconchain/premium/"
    "urpd_heatmap_supply/urpd_heatmap_supply_light.html"
)
DEFAULT_CACHE_PATH = ROOT_DIR / ".cache" / "urpd_heatmap_supply_light.html"
DEFAULT_OUTPUT_PATH = ROOT_DIR / "data" / "urpd_history_backfill.json.gz"

CHUNK_BYTES = 4 * 1024 * 1024  # 4 MiB per Range request for resilience
CONNECT_TIMEOUT_SEC = 15
READ_TIMEOUT_SEC = 90
MAX_CHUNK_RETRIES = 10

DTYPE_STRUCT_MAP: dict[str, tuple[str, int]] = {
    "f8": ("<d", 8),
    "f4": ("<f", 4),
    "i8": ("<q", 8),
    "u8": ("<Q", 8),
    "i4": ("<i", 4),
    "u4": ("<I", 4),
    "i2": ("<h", 2),
    "u2": ("<H", 2),
    "i1": ("<b", 1),
    "u1": ("<B", 1),
}


def utc_now_iso() -> str:
    """Return current UTC ISO-8601 timestamp."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def resolve_cdn_url(session: requests.Session, url: str) -> str:
    """Follow CheckOnChain wrapper page <iframe src=...> if a wrapper URL is given."""
    if "charts-cdn.checkonchain.com" in url:
        return url
    resp = session.get(url, timeout=(CONNECT_TIMEOUT_SEC, 30), headers={"User-Agent": "Mozilla/5.0"})
    if resp.status_code == 200 and len(resp.content) < 65536:
        m = re.search(r'<iframe[^>]+src=["\']([^"\']+)["\']', resp.text, flags=re.IGNORECASE)
        if m:
            iframe_url = m.group(1).strip()
            print(f"[URPD] Resolved wrapper iframe -> {iframe_url}")
            return iframe_url
    return url


def probe_remote_file(session: requests.Session, url: str) -> dict[str, Any]:
    """Probe exact total byte size and metadata using a 1-byte Range request."""
    headers = {
        "User-Agent": "Mozilla/5.0 (compatible; btc-monitor-urpd-backfill/1.0)",
        "Accept-Encoding": "identity",
        "Range": "bytes=0-0",
    }
    last_exc: Exception | None = None
    for attempt in range(5):
        try:
            resp = session.get(url, headers=headers, timeout=(CONNECT_TIMEOUT_SEC, 30))
            if resp.status_code == 206:
                cr = resp.headers.get("Content-Range", "")
                m = re.match(r"bytes\s+\d+-\d+/(\d+)", cr)
                total = int(m.group(1)) if m else None
                return {
                    "total_bytes": total,
                    "supports_range": True,
                    "last_modified": resp.headers.get("Last-Modified"),
                    "etag": resp.headers.get("ETag"),
                }
            if resp.status_code == 200:
                cl = resp.headers.get("Content-Length")
                return {
                    "total_bytes": int(cl) if cl and cl.isdigit() else None,
                    "supports_range": False,
                    "last_modified": resp.headers.get("Last-Modified"),
                    "etag": resp.headers.get("ETag"),
                    "full_content": resp.content,
                }
            last_exc = RuntimeError(f"Probe HTTP {resp.status_code}")
        except Exception as exc:
            last_exc = exc
        time.sleep(1.5 * (attempt + 1))
    raise RuntimeError(f"Failed to probe remote URPD HTML: {last_exc}")


def download_with_resume(
    url: str,
    cache_path: Path,
    force_refresh: bool = False,
) -> tuple[Path, dict[str, Any]]:
    """Download target HTML with HTTP Range resume and completeness verification."""
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    part_path = cache_path.with_suffix(".html.part")
    session = requests.Session()

    target_url = resolve_cdn_url(session, url)
    probe = probe_remote_file(session, target_url)
    expected_bytes: int | None = probe.get("total_bytes")
    print(
        f"[URPD] Remote probe: total_bytes={expected_bytes:,} "
        f"supports_range={probe['supports_range']} last_modified={probe.get('last_modified')}"
        if expected_bytes
        else f"[URPD] Remote probe: total_bytes=unknown supports_range={probe['supports_range']}"
    )

    if cache_path.exists() and not force_refresh:
        cached_size = cache_path.stat().st_size
        tail_ok = check_html_tail(cache_path)
        if tail_ok and (expected_bytes is None or cached_size == expected_bytes):
            print(f"[URPD] Reusing verified local cache: {cache_path} ({cached_size:,} bytes)")
            return cache_path, {
                "url": target_url,
                "expected_bytes": expected_bytes,
                "downloaded_bytes": cached_size,
                "from_cache": True,
                "last_modified": probe.get("last_modified"),
            }
        print(
            f"[URPD] Existing cache mismatch/incomplete (cached={cached_size}, expected={expected_bytes}, tail_ok={tail_ok}); re-downloading."
        )

    if "full_content" in probe and expected_bytes is None:
        part_path.write_bytes(probe["full_content"])
        if not check_html_tail(part_path):
            raise RuntimeError("Downloaded HTML missing closing </html> tag (truncated).")
        part_path.replace(cache_path)
        return cache_path, {
            "url": target_url,
            "expected_bytes": cache_path.stat().st_size,
            "downloaded_bytes": cache_path.stat().st_size,
            "from_cache": False,
            "last_modified": probe.get("last_modified"),
        }

    if force_refresh and part_path.exists():
        part_path.unlink()

    if expected_bytes is not None and probe["supports_range"]:
        offset = part_path.stat().st_size if part_path.exists() else 0
        if offset > expected_bytes:
            part_path.unlink()
            offset = 0

        if offset > 0:
            print(f"[URPD] Resuming .part file from byte {offset:,} / {expected_bytes:,}")

        with part_path.open("ab" if offset > 0 else "wb") as fh:
            while offset < expected_bytes:
                end = min(expected_bytes - 1, offset + CHUNK_BYTES - 1)
                headers = {
                    "User-Agent": "Mozilla/5.0 (compatible; btc-monitor-urpd-backfill/1.0)",
                    "Accept-Encoding": "identity",
                    "Range": f"bytes={offset}-{end}",
                }
                chunk_data: bytes | None = None
                last_err: Exception | None = None

                for attempt in range(MAX_CHUNK_RETRIES):
                    try:
                        resp = session.get(
                            target_url,
                            headers=headers,
                            timeout=(CONNECT_TIMEOUT_SEC, READ_TIMEOUT_SEC),
                            stream=True,
                        )
                        if resp.status_code not in (200, 206):
                            raise RuntimeError(f"HTTP {resp.status_code} on range {offset}-{end}")
                        buf = bytearray()
                        for piece in resp.iter_content(chunk_size=262144):
                            if piece:
                                buf.extend(piece)
                        if resp.status_code == 206:
                            expected_chunk_len = end - offset + 1
                            if len(buf) != expected_chunk_len:
                                raise RuntimeError(
                                    f"Short range read: got {len(buf)} bytes, expected {expected_chunk_len}"
                                )
                        chunk_data = bytes(buf)
                        break
                    except Exception as exc:
                        last_err = exc
                        delay = min(30.0, 1.5 * (2 ** min(attempt, 4)))
                        print(
                            f"  [RETRY {attempt + 1}/{MAX_CHUNK_RETRIES}] range {offset}-{end} failed: {exc}; waiting {delay:.1f}s"
                        )
                        time.sleep(delay)

                if chunk_data is None:
                    raise RuntimeError(f"Aborted download at byte {offset}: {last_err}")

                fh.write(chunk_data)
                fh.flush()
                offset += len(chunk_data)
                pct = (offset / expected_bytes) * 100.0
                print(f"[URPD] Downloaded {offset:,} / {expected_bytes:,} bytes ({pct:.1f}%)")
    else:
        # Non-Range streaming fallback
        last_err = None
        for attempt in range(MAX_CHUNK_RETRIES):
            try:
                resp = session.get(
                    target_url,
                    headers={
                        "User-Agent": "Mozilla/5.0",
                        "Accept-Encoding": "identity",
                    },
                    timeout=(CONNECT_TIMEOUT_SEC, READ_TIMEOUT_SEC),
                    stream=True,
                )
                if resp.status_code != 200:
                    raise RuntimeError(f"HTTP {resp.status_code}")
                written = 0
                with part_path.open("wb") as fh:
                    for piece in resp.iter_content(chunk_size=262144):
                        if piece:
                            fh.write(piece)
                            written += len(piece)
                if expected_bytes is not None and written != expected_bytes:
                    raise RuntimeError(f"Stream truncated: {written} != {expected_bytes}")
                break
            except Exception as exc:
                last_err = exc
                delay = min(30.0, 2.0 * (attempt + 1))
                print(f"  [RETRY {attempt + 1}/{MAX_CHUNK_RETRIES}] full stream failed: {exc}; waiting {delay:.1f}s")
                time.sleep(delay)
        else:
            raise RuntimeError(f"Full stream download failed: {last_err}")

    actual_bytes = part_path.stat().st_size
    if expected_bytes is not None and actual_bytes != expected_bytes:
        raise RuntimeError(f"Size verification failed: got {actual_bytes}, expected {expected_bytes}")
    if not check_html_tail(part_path):
        raise RuntimeError("HTML completeness verification failed: missing closing </html> tag.")

    part_path.replace(cache_path)
    print(f"[URPD] Download verified complete: {cache_path} ({actual_bytes:,} bytes)")
    return cache_path, {
        "url": target_url,
        "expected_bytes": expected_bytes,
        "downloaded_bytes": actual_bytes,
        "from_cache": False,
        "last_modified": probe.get("last_modified"),
    }


def check_html_tail(path: Path) -> bool:
    """Verify HTML file ends with </html> (or </script> + </html>)."""
    size = path.stat().st_size
    if size < 512:
        return False
    with path.open("rb") as fh:
        fh.seek(max(0, size - 4096))
        tail = fh.read().decode("utf-8", errors="ignore").lower()
    return "</html>" in tail


def skip_ws(text: str, idx: int) -> int:
    """Advance index past whitespace."""
    n = len(text)
    while idx < n and text[idx].isspace():
        idx += 1
    return idx


def decode_plotly_bdata(obj: Any) -> Any:
    """Decode Plotly 3.x typed binary object {dtype, bdata, shape?} or return standard value."""
    if not isinstance(obj, dict) or "bdata" not in obj or "dtype" not in obj:
        return obj

    dtype = str(obj["dtype"]).strip()
    if dtype not in DTYPE_STRUCT_MAP:
        raise ValueError(f"Unsupported Plotly binary dtype: {dtype}")
    fmt_char, item_size = DTYPE_STRUCT_MAP[dtype]
    raw = base64.b64decode(obj["bdata"])
    if len(raw) % item_size != 0:
        raise ValueError(f"Binary payload byte length {len(raw)} not divisible by {item_size} for dtype={dtype}")
    count = len(raw) // item_size
    # Use struct.unpack on little-endian typed array
    unpack_fmt = "<" + fmt_char[1] * count
    flat = list(struct.unpack(unpack_fmt, raw))

    shape_raw = obj.get("shape")
    if not shape_raw:
        return flat
    dims = [int(p.strip()) for p in str(shape_raw).split(",") if p.strip()]
    if len(dims) == 1:
        return flat[: dims[0]]
    if len(dims) == 2:
        rows, cols = dims
        if rows * cols != len(flat):
            raise ValueError(f"Shape {dims} mismatch flat length {len(flat)}")
        return [flat[r * cols : (r + 1) * cols] for r in range(rows)]
    raise ValueError(f"Unsupported Plotly binary shape dimensions: {dims}")


def extract_plotly_args(html_path: Path) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Extract (traces, layout) from Plotly.newPlot(divId, traces, layout, config) cleanly."""
    print(f"[URPD] Reading HTML into memory for JSONDecoder parse ({html_path.stat().st_size:,} bytes)...")
    text = html_path.read_text(encoding="utf-8", errors="strict")

    anchor = text.find("Plotly.newPlot(")
    if anchor == -1:
        raise RuntimeError("Could not find 'Plotly.newPlot(' in downloaded HTML.")

    decoder = json.JSONDecoder()
    pos = anchor + len("Plotly.newPlot(")

    # Arg 1: divId string
    pos = skip_ws(text, pos)
    if text[pos] == '"':
        _, pos = decoder.raw_decode(text, pos)
    else:
        comma = text.find(",", pos)
        if comma == -1:
            raise RuntimeError("Malformed Plotly.newPlot argument 1.")
        pos = comma

    pos = skip_ws(text, pos)
    if text[pos] != ",":
        raise RuntimeError(f"Expected ',' after divId at {pos}, found {text[pos:pos+10]!r}")
    pos = skip_ws(text, pos + 1)

    # Arg 2: traces array
    traces, pos = decoder.raw_decode(text, pos)
    if not isinstance(traces, list):
        raise RuntimeError("Plotly traces argument is not a list.")

    # Arg 3: layout object
    layout: dict[str, Any] = {}
    pos = skip_ws(text, pos)
    if pos < len(text) and text[pos] == ",":
        pos = skip_ws(text, pos + 1)
        if pos < len(text) and text[pos] == "{":
            layout, _ = decoder.raw_decode(text, pos)

    return traces, layout


def normalize_date_str(val: Any) -> str:
    """Normalize date/timestamp strings cleanly to YYYY-MM-DD when possible."""
    s = str(val).strip()
    if len(s) >= 10 and s[4] == "-" and s[7] == "-":
        return s[:10]
    return s


def round_supply(val: Any) -> float | None:
    """Convert supply value to rounded finite float or None if missing/NaN."""
    if val is None or isinstance(val, bool):
        return None
    try:
        num = float(val)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(num):
        return None
    if abs(num) < 1e-9:
        return 0.0
    return round(num, 4)


def round_price(val: Any) -> float | None:
    """Convert price value cleanly to finite float or None."""
    if val is None or isinstance(val, bool):
        return None
    try:
        num = float(val)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(num):
        return None
    return round(num, 2)


def align_scatter_trace(trace: dict[str, Any] | None, dates: list[str]) -> list[float | None] | None:
    """Align a Plotly scatter trace (daily or hourly) onto target YYYY-MM-DD dates."""
    if trace is None:
        return None
    px_x = decode_plotly_bdata(trace.get("x"))
    px_y = decode_plotly_bdata(trace.get("y"))
    if not isinstance(px_x, list) or not isinstance(px_y, list) or len(px_x) != len(px_y):
        return None
    by_date: dict[str, float] = {}
    for xv, yv in zip(px_x, px_y):
        d_str = normalize_date_str(xv)
        p_val = round_price(yv)
        if p_val is not None and p_val > 0:
            by_date[d_str] = p_val
    return [by_date.get(d) for d in dates]


def process_urpd_traces(
    traces: list[dict[str, Any]],
    layout: dict[str, Any],
    download_meta: dict[str, Any],
) -> dict[str, Any]:
    """Decode URPD heatmap (1D XYZ triplets or 2D matrix) + overlay lines with validation."""
    trace_summaries: list[dict[str, Any]] = []
    heatmap_trace: dict[str, Any] | None = None
    scatter_by_name: dict[str, dict[str, Any]] = {}

    for idx, tr in enumerate(traces):
        if not isinstance(tr, dict):
            continue
        t_type = str(tr.get("type") or "").lower()
        t_name = str(tr.get("name") or f"trace_{idx}").strip()
        trace_summaries.append({"index": idx, "type": t_type, "name": t_name, "keys": sorted(tr.keys())})
        if t_type == "heatmap" and "z" in tr and heatmap_trace is None:
            heatmap_trace = tr
        elif t_type in ("scatter", "scattergl") and "x" in tr and "y" in tr:
            scatter_by_name[t_name.lower()] = tr

    print("[URPD] Discovered traces:", json.dumps(trace_summaries, ensure_ascii=False))
    if heatmap_trace is None:
        raise RuntimeError("No heatmap trace with 'z' data found in Plotly traces.")

    raw_x = decode_plotly_bdata(heatmap_trace.get("x"))
    raw_y = decode_plotly_bdata(heatmap_trace.get("y"))
    raw_z = decode_plotly_bdata(heatmap_trace.get("z"))

    if not isinstance(raw_x, list) or not isinstance(raw_y, list) or not isinstance(raw_z, list):
        raise RuntimeError("Decoded x/y/z are not lists.")

    is_xyz_triplets = (
        len(raw_z) > 0
        and not isinstance(raw_z[0], list)
        and len(raw_x) == len(raw_y) == len(raw_z)
    )

    raw_triplets_count: int | None = None
    duplicate_triplets = 0

    if is_xyz_triplets:
        raw_order = "xyz_triplets"
        raw_triplets_count = len(raw_z)
        norm_triplets: list[tuple[str, float, float | None]] = []
        date_set: set[str] = set()
        price_set: set[float] = set()
        for xv, yv, zv in zip(raw_x, raw_y, raw_z):
            d_str = normalize_date_str(xv)
            p_val = round_price(yv)
            if p_val is None:
                raise RuntimeError(f"Non-numeric price value in XYZ triplet: {yv!r}")
            s_val = round_supply(zv)
            date_set.add(d_str)
            price_set.add(p_val)
            norm_triplets.append((d_str, p_val, s_val))

        dates = sorted(date_set)
        prices = sorted(price_set)
        d_map = {d: i for i, d in enumerate(dates)}
        p_map = {p: i for i, p in enumerate(prices)}
        n_dates = len(dates)
        n_prices = len(prices)

        z_by_date: list[list[float | None]] = [[None] * n_prices for _ in range(n_dates)]
        for d_str, p_val, s_val in norm_triplets:
            di = d_map[d_str]
            pi = p_map[p_val]
            if z_by_date[di][pi] is not None:
                duplicate_triplets += 1
            z_by_date[di][pi] = s_val
        print(
            f"[URPD] Decoded XYZ triplets: count={raw_triplets_count:,}, duplicates={duplicate_triplets}, "
            f"grid=({n_dates} dates x {n_prices} prices)"
        )
    else:
        dates = [normalize_date_str(v) for v in raw_x]
        prices_raw = [round_price(v) for v in raw_y]
        if any(p is None for p in prices_raw):
            raise RuntimeError("Heatmap price axis contains non-numeric entries.")
        prices = [float(p) for p in prices_raw if p is not None]

        n_dates = len(dates)
        n_prices = len(prices)
        n_rows = len(raw_z)
        n_cols = len(raw_z[0]) if n_rows > 0 and isinstance(raw_z[0], list) else 0
        print(f"[URPD] Raw 2D dimensions: len(x/dates)={n_dates}, len(y/prices)={n_prices}, shape(z)=({n_rows}, {n_cols})")

        if n_rows == n_prices and n_cols == n_dates:
            raw_order = "price_date"
            z_by_date = []
            for c in range(n_dates):
                z_by_date.append([round_supply(raw_z[r][c]) for r in range(n_prices)])
        elif n_rows == n_dates and n_cols == n_prices:
            raw_order = "date_price"
            z_by_date = [
                [round_supply(raw_z[r][c]) for c in range(n_prices)]
                for r in range(n_dates)
            ]
        else:
            raise RuntimeError(
                f"Matrix dimension mismatch: shape(z)=({n_rows}, {n_cols}) vs dates={n_dates}, prices={n_prices}"
            )

        if len(prices) >= 2 and prices[0] > prices[-1]:
            prices.reverse()
            z_by_date = [list(reversed(row)) for row in z_by_date]

    # Parse BTC spot price & cost-basis reference overlays aligned by date
    price_trace = scatter_by_name.get("price") or next(iter(scatter_by_name.values()), None)
    true_mean_trace = scatter_by_name.get("true mean price")
    sth_cb_trace = scatter_by_name.get("sth cost basis")

    btc_price_by_date = align_scatter_trace(price_trace, dates)
    true_mean_by_date = align_scatter_trace(true_mean_trace, dates)
    sth_cb_by_date = align_scatter_trace(sth_cb_trace, dates)
    price_trace_name = str(price_trace.get("name") or "Price") if price_trace else None

    # Compute sanity stats (nulls remain null — never fabricated as 0)
    non_zero_cells = 0
    null_cells = 0
    daily_totals: list[float] = []
    max_cell_val = 0.0
    min_non_zero_val: float | None = None
    for row in z_by_date:
        day_sum = 0.0
        for v in row:
            if v is None:
                null_cells += 1
            else:
                if v > 0:
                    non_zero_cells += 1
                    day_sum += v
                    if v > max_cell_val:
                        max_cell_val = v
                    if min_non_zero_val is None or v < min_non_zero_val:
                        min_non_zero_val = v
        daily_totals.append(round(day_sum, 4))

    total_cells = n_dates * n_prices
    first_date = dates[0] if dates else None
    last_date = dates[-1] if dates else None
    first_day_supply = daily_totals[0] if daily_totals else None
    last_day_supply = daily_totals[-1] if daily_totals else None

    # Extract layout title if available
    layout_title = None
    title_obj = layout.get("title")
    if isinstance(title_obj, dict):
        layout_title = title_obj.get("text")
    elif isinstance(title_obj, str):
        layout_title = title_obj

    print(
        f"[URPD] Normalized [date][price]=({len(dates)}, {len(prices)}) from {raw_order} | "
        f"dates: {first_date} -> {last_date}"
    )
    print(
        f"[URPD] Price buckets: min=${prices[0]:,.2f}, max=${prices[-1]:,.2f} | "
        f"non_zero={non_zero_cells:,}/{total_cells:,}, nulls={null_cells:,}, "
        f"min_bucket={min_non_zero_val or 0:,.2f} BTC, max_bucket={max_cell_val:,.2f} BTC"
    )
    print(
        f"[URPD] Supply sanity check: first_day={first_day_supply:,.2f} BTC, "
        f"latest_day={last_day_supply:,.2f} BTC"
    )

    metadata = {
        "schema_version": 1,
        "urpd_type": "standard_utxo_non_entity_adjusted",
        "urpd_note": "Standard UTXO Realized Price Distribution (non-entity-adjusted); free tier baseline.",
        "threshold_note": (
            "CheckOnChain heatmap only emits buckets >= ~5,000 BTC; "
            "null cells represent < 5,000 BTC or unpopulated price levels (never fabricated as 0)."
        ),
        "source": "checkonchain",
        "source_url": download_meta.get("url"),
        "source_last_modified": download_meta.get("last_modified"),
        "chart_title": layout_title,
        "generated_at_utc": utc_now_iso(),
        "download_verified": {
            "expected_bytes": download_meta.get("expected_bytes"),
            "downloaded_bytes": download_meta.get("downloaded_bytes"),
            "complete_html": True,
            "from_cache": download_meta.get("from_cache"),
        },
        "matrix_order": "date_price",
        "source_matrix_order": raw_order,
        "raw_triplets_count": raw_triplets_count,
        "duplicate_triplets": duplicate_triplets,
        "dates_count": len(dates),
        "prices_count": len(prices),
        "start_date": first_date,
        "end_date": last_date,
        "min_price_bucket": prices[0] if prices else None,
        "max_price_bucket": prices[-1] if prices else None,
        "unit": "BTC",
        "non_zero_cells": non_zero_cells,
        "null_cells": null_cells,
        "min_non_zero_bucket_btc": round(min_non_zero_val, 4) if min_non_zero_val is not None else None,
        "max_bucket_supply_btc": round(max_cell_val, 4),
        "first_day_total_supply_btc": first_day_supply,
        "latest_day_total_supply_btc": last_day_supply,
        "btc_price_trace_name": price_trace_name,
        "traces_found": trace_summaries,
    }

    payload: dict[str, Any] = {
        "metadata": metadata,
        "dates": dates,
        "prices": prices,
        "daily_total_supply_btc": daily_totals,
        "supply_btc": z_by_date,
    }
    if btc_price_by_date is not None:
        payload["btc_price"] = btc_price_by_date
    if true_mean_by_date is not None:
        payload["true_mean_price"] = true_mean_by_date
    if sth_cb_by_date is not None:
        payload["sth_cost_basis"] = sth_cb_by_date

    return payload


def write_gzip_json(path: Path, payload: dict[str, Any]) -> tuple[int, int]:
    """Serialize compact JSON and write atomically as gzip archive."""
    path.parent.mkdir(parents=True, exist_ok=True)
    raw_bytes = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    tmp_path = path.with_suffix(".gz.tmp")
    with gzip.open(tmp_path, "wb", compresslevel=6) as gz:
        gz.write(raw_bytes)
    tmp_path.replace(path)
    return len(raw_bytes), path.stat().st_size


def main() -> int:
    parser = argparse.ArgumentParser(description="One-time CheckOnChain URPD historical backfill.")
    parser.add_argument("--url", default=DEFAULT_URL, help="URPD Plotly HTML URL")
    parser.add_argument("--cache", type=Path, default=DEFAULT_CACHE_PATH, help="Local HTML cache path")
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT_PATH, help="Output .json.gz path")
    parser.add_argument("--force-download", action="store_true", help="Ignore existing cache and re-download")
    args = parser.parse_args()

    html_path, download_meta = download_with_resume(
        url=args.url,
        cache_path=args.cache,
        force_refresh=args.force_download,
    )
    traces, layout = extract_plotly_args(html_path)
    payload = process_urpd_traces(traces, layout, download_meta)
    raw_size, gz_size = write_gzip_json(args.output, payload)
    ratio = (gz_size / raw_size * 100.0) if raw_size else 0.0
    print(
        f"[URPD] Saved {args.output} | gzip={gz_size:,} bytes ({gz_size/1024/1024:.2f} MB) | "
        f"raw_json={raw_size:,} bytes ({raw_size/1024/1024:.2f} MB, {ratio:.1f}%)"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
