#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
URPD 连通性与数据自检（纯只读）

用途
----
为 btc-monitor 的 URPD 筹码分布模块提供上线前的连通性探测与数据口径自检。
本脚本 **只做网络读取与校验**：不写任何文件、不落库、不改动任何现有数据。

口径声明
--------
两个数据源提供的都是「普通 URPD」（UTXO 级成本价直方图），
**不是** Entity-Adjusted URPD。本脚本会显式断言 newhedge 的 weight 仍为 `raw`，
一旦上游改成加权口径（cointime / coinflow）或新增实体调整口径，校验即失败。

数据源
------
主源  newhedge   GET https://newhedge.io/api/v1/analytics/urpd_snapshot?cohort=all&weight=raw
副源  bgeometrics GET https://api.bgeometrics.com/v1/urpd
      副源仅作参考比对：其总量比流通量少约 9%（缺口集中在最低价格桶），
      因此不参与「是否通过」的判定，只做漂移监控。

退出码
------
0  主源通过（副源通过或已降级）
1  主源不可用（网络 / HTTP / 非 JSON）
2  主源数据校验失败（口径、结构、桶数、总量、求和一致性）
3  主源通过，但副源异常（降级，不阻断主流程）

用法
----
python scripts/connectivity_check.py             # 人类可读摘要
python scripts/connectivity_check.py --json      # 机器可读 JSON
python scripts/connectivity_check.py --strict    # 副源异常也返回非零
python scripts/connectivity_check.py --timeout 60 --retries 3
"""

from __future__ import annotations

import argparse
import json
import random
import ssl
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

# ---------------------------------------------------------------- 常量与阈值

NEWHEDGE_URL = (
    "https://newhedge.io/api/v1/analytics/urpd_snapshot?cohort=all&weight=raw"
)
BGEOMETRICS_URL = "https://api.bgeometrics.com/v1/urpd"

# 浏览器 UA。newhedge 前置 Cloudflare，非浏览器 UA 更容易吃到 403/503 挑战。
DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)

# 主源结构阈值（依据 2026-12 实测：1035 桶 / log200 / 20,123,701 BTC）
BUCKET_MIN, BUCKET_MAX = 1000, 1100
SUPPLY_MIN, SUPPLY_MAX = 19_500_000.0, 21_000_000.0
SUM_REL_TOL = 1e-6          # Σ桶 supply 与 total_supply 的相对误差容忍
STALE_DAYS = 3              # 快照日期超过 N 天视为陈旧（仅告警）

# 副源参考阈值（bgeometrics 已知比流通量少约 9%，故单独设带宽）
BG_BUCKET_MIN, BG_BUCKET_MAX = 50, 90
BG_SUPPLY_MIN, BG_SUPPLY_MAX = 16_500_000.0, 19_500_000.0
BG_GAP_WARN = 0.12          # 与主源的缺口超过 12% 视为口径漂移

EXIT_OK = 0
EXIT_PRIMARY_UNREACHABLE = 1
EXIT_PRIMARY_INVALID = 2
EXIT_SECONDARY_DEGRADED = 3

# ---------------------------------------------------------------- 证书上下文

def build_ssl_context() -> tuple[ssl.SSLContext, str]:
    """
    以系统默认证书库为底，再「叠加」certifi 的 CA 包（而不是替换）。

    原因：api.bgeometrics.com 的证书链根是较新的 Let's Encrypt
    「ISRG Root YE」（2026-05 起启用），老证书库会误报
    "certificate has expired"。GitHub Actions 的 ubuntu 镜像通常已是最新，
    但自建 runner / 老镜像会踩这个坑。

    注意这里用 load_verify_locations 追加而非 cafile 替换：
    某些环境里 certifi 版本可能比系统库更旧，直接替换反而会丢掉新根。
    叠加后是两者并集，任一命中即可通过。
    """
    ctx = ssl.create_default_context()
    try:
        import certifi  # 可选依赖，缺失不影响主流程

        ctx.load_verify_locations(cafile=certifi.where())
        return ctx, "system+certifi"
    except Exception:
        return ctx, "system"


SSL_CONTEXT, CA_SOURCE = build_ssl_context()


# ---------------------------------------------------------------- HTTP 读取

class FetchError(Exception):
    """网络层失败（不可用）。"""

    def __init__(self, message: str, *, status: int | None = None, hint: str | None = None):
        super().__init__(message)
        self.status = status
        self.hint = hint


def fetch_json(url: str, *, timeout: float, retries: int, ua: str) -> tuple[dict | list, dict]:
    """
    读取 JSON，带指数退避重试。

    429 不重试：那是配额问题，重试只会把窗口耗得更狠。
    返回 (payload, meta)。
    """
    headers = {
        "User-Agent": ua,
        "Accept": "application/json",
        "Accept-Language": "en-US,en;q=0.9",
        "Cache-Control": "no-cache",
    }
    last: FetchError | None = None
    started = time.monotonic()

    for attempt in range(1, retries + 1):
        try:
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=timeout, context=SSL_CONTEXT) as resp:
                status = resp.status
                raw = resp.read()
            elapsed_ms = int((time.monotonic() - started) * 1000)
            try:
                payload = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                raise FetchError(
                    "响应不是 JSON（%d 字节）" % len(raw),
                    status=status,
                    hint="很可能是 Cloudflare 挑战页或上游改版，检查 UA 与端点路径",
                )
            return payload, {"http_status": status, "elapsed_ms": elapsed_ms, "attempts": attempt}

        except urllib.error.HTTPError as exc:
            if exc.code == 429:
                raise FetchError(
                    "HTTP 429 限流",
                    status=429,
                    hint="bgeometrics 匿名额度为 10 次/小时、15 次/天，请稍后重试",
                ) from exc
            last = FetchError("HTTP %d" % exc.code, status=exc.code)
            if exc.code in (401, 403, 503):
                last.hint = "401/403/503 常见于 Cloudflare 机器人挑战或上游加鉴权"
        except urllib.error.URLError as exc:
            reason = str(getattr(exc, "reason", exc))
            hint = None
            if "CERTIFICATE_VERIFY_FAILED" in reason:
                hint = (
                    "证书链校验失败：上游使用 ISRG Root YE 等新根，"
                    "请更新 ca-certificates 或 pip install certifi"
                )
            last = FetchError("连接失败：%s" % reason, hint=hint)
        except (TimeoutError, OSError) as exc:
            last = FetchError("超时或连接中断：%s" % type(exc).__name__)

        if attempt < retries:
            # 指数退避 + 抖动，避免同时重试打在同一秒
            time.sleep(min(2 ** (attempt - 1), 8) + random.uniform(0, 0.5))

    raise last or FetchError("未知失败")


# ---------------------------------------------------------------- 校验工具

def add_check(checks: list, name: str, ok: bool, detail: str) -> bool:
    checks.append({"name": name, "ok": bool(ok), "detail": detail})
    return ok


def parse_snapshot_date(value) -> datetime | None:
    if not isinstance(value, str):
        return None
    for fmt in ("%Y-%m-%d", "%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%dT%H:%M:%S"):
        try:
            dt = datetime.strptime(value.replace("+00:00", "Z"), fmt.replace("%z", "Z"))
            return dt.replace(tzinfo=dt.tzinfo or timezone.utc)
        except ValueError:
            continue
    return None


# ---------------------------------------------------------------- 主源校验

def check_newhedge(*, timeout: float, retries: int, ua: str) -> dict:
    result = {
        "role": "primary",
        "source": "newhedge",
        "url": NEWHEDGE_URL,
        "ok": False,
        "exit_code": EXIT_PRIMARY_UNREACHABLE,
        "checks": [],
        "warnings": [],
        "metrics": {},
    }
    checks = result["checks"]

    try:
        payload, meta = fetch_json(NEWHEDGE_URL, timeout=timeout, retries=retries, ua=ua)
    except FetchError as exc:
        result["error"] = {"message": str(exc), "hint": exc.hint, "http_status": exc.status}
        add_check(checks, "可访问性", False, str(exc))
        return result

    result["meta"] = meta
    # 到这里网络已通，后续任何失败都属「数据/口径」问题，退出码改为 2
    result["exit_code"] = EXIT_PRIMARY_INVALID

    if not add_check(checks, "响应为 JSON 对象", isinstance(payload, dict), type(payload).__name__):
        return result

    # --- 口径断言：必须是普通 URPD、全量 cohort
    weight = payload.get("weight")
    cohort = payload.get("cohort")
    add_check(checks, "口径 weight=raw", weight == "raw", "weight=%r" % (weight,))
    add_check(checks, "cohort=all", cohort == "all", "cohort=%r" % (cohort,))

    # --- 结构
    buckets = payload.get("buckets")
    if not add_check(checks, "buckets 为数组", isinstance(buckets, list), type(buckets).__name__):
        return result

    n = len(buckets)
    add_check(
        checks,
        "桶数量 %d~%d" % (BUCKET_MIN, BUCKET_MAX),
        BUCKET_MIN <= n <= BUCKET_MAX,
        "实际 %d 桶" % n,
    )

    bad = []
    supplies = []
    floors = []
    for idx, b in enumerate(buckets):
        if not isinstance(b, dict):
            bad.append(idx)
            continue
        s, p = b.get("supply"), b.get("price_floor")
        if not isinstance(s, (int, float)) or not isinstance(p, (int, float)):
            bad.append(idx)
            continue
        if s < 0:
            bad.append(idx)
            continue
        supplies.append(float(s))
        floors.append(float(p))
    add_check(
        checks,
        "每桶含数值型 supply / price_floor",
        not bad,
        "异常桶索引 %s" % (bad[:5] if bad else "无"),
    )

    # --- 价格边界单调（结构合理性）
    monotonic = all(floors[i] <= floors[i + 1] for i in range(len(floors) - 1)) if floors else False
    add_check(checks, "price_floor 单调不减", monotonic, "%d 个边界" % len(floors))

    # --- 总量与求和一致性
    total = payload.get("total_supply")
    total_ok = isinstance(total, (int, float)) and SUPPLY_MIN <= float(total) <= SUPPLY_MAX
    add_check(
        checks,
        "total_supply 在 %.1fM~%.1fM" % (SUPPLY_MIN / 1e6, SUPPLY_MAX / 1e6),
        total_ok,
        "total_supply=%s" % (total,),
    )

    summed = sum(supplies)
    rel = abs(summed / float(total) - 1) if total_ok and total else None
    add_check(
        checks,
        "Σ桶 supply ≈ total_supply",
        rel is not None and rel <= SUM_REL_TOL,
        "Σ=%.2f / total=%.2f / 相对误差=%s"
        % (summed, float(total) if total_ok else 0.0, "n/a" if rel is None else "%.2e" % rel),
    )

    # --- 快照新鲜度（仅告警，不判失败）
    snap = parse_snapshot_date(payload.get("date"))
    if snap is None:
        result["warnings"].append("无法解析 date 字段：%r" % (payload.get("date"),))
    else:
        age = (datetime.now(timezone.utc) - snap).days
        if age > STALE_DAYS:
            result["warnings"].append(
                "快照日期 %s 距今 %d 天，可能上游未更新" % (payload.get("date"), age)
            )

    # --- 摘要指标（只在内存里算，不落盘）
    if supplies:
        top = sorted(zip(floors, supplies), key=lambda x: x[1], reverse=True)[:3]
        result["metrics"] = {
            "date": payload.get("date"),
            "close": payload.get("close"),
            "weight": weight,
            "cohort": cohort,
            "aggregation": payload.get("aggregation"),
            "buckets": n,
            "total_supply": round(float(total), 2) if total_ok else None,
            "sum_supply": round(summed, 2),
            "sum_rel_error": rel,
            "price_floor_min": floors[0] if floors else None,
            "price_floor_max": floors[-1] if floors else None,
            "top_buckets": [
                {"price_floor": p, "supply": round(s, 2)} for p, s in top
            ],
        }

    result["ok"] = all(c["ok"] for c in checks)
    result["exit_code"] = EXIT_OK if result["ok"] else EXIT_PRIMARY_INVALID
    return result


# ---------------------------------------------------------------- 副源校验

def check_bgeometrics(*, timeout: float, retries: int, ua: str) -> dict:
    """
    副源仅作参考。它已知比流通量少约 9%，所以这里的断言带宽更松，
    失败不阻断主流程，只用于发现「口径漂移」。
    """
    result = {
        "role": "secondary",
        "source": "bgeometrics",
        "url": BGEOMETRICS_URL,
        "ok": False,
        "checks": [],
        "warnings": [],
        "metrics": {},
    }
    checks = result["checks"]

    try:
        payload, meta = fetch_json(BGEOMETRICS_URL, timeout=timeout, retries=retries, ua=ua)
    except FetchError as exc:
        result["error"] = {"message": str(exc), "hint": exc.hint, "http_status": exc.status}
        add_check(checks, "可访问性", False, str(exc))
        return result

    result["meta"] = meta

    if not add_check(checks, "响应为 JSON 数组", isinstance(payload, list), type(payload).__name__):
        return result
    if not add_check(checks, "数组非空", bool(payload), "len=%d" % len(payload)):
        return result

    rows = [r for r in payload if isinstance(r, dict)]
    n = len(rows)
    add_check(
        checks,
        "桶数量 %d~%d" % (BG_BUCKET_MIN, BG_BUCKET_MAX),
        BG_BUCKET_MIN <= n <= BG_BUCKET_MAX,
        "实际 %d 桶" % n,
    )

    supplies = [r.get("btcSupply") for r in rows]
    numeric = all(isinstance(s, (int, float)) and s >= 0 for s in supplies)
    add_check(checks, "每桶含数值型 btcSupply", numeric, "异常 %d 条" % sum(
        1 for s in supplies if not isinstance(s, (int, float)) or s < 0
    ))

    summed = sum(float(s) for s in supplies if isinstance(s, (int, float)))
    in_band = BG_SUPPLY_MIN <= summed <= BG_SUPPLY_MAX
    add_check(
        checks,
        "总量在 %.1fM~%.1fM（参考带）" % (BG_SUPPLY_MIN / 1e6, BG_SUPPLY_MAX / 1e6),
        in_band,
        "Σ=%.2f" % summed,
    )

    dates = {r.get("theDate") for r in rows if r.get("theDate")}
    add_check(checks, "单次返回仅一个日期", len(dates) == 1, "日期集合 %s" % sorted(dates)[:3])

    result["metrics"] = {
        "date": sorted(dates)[0] if dates else None,
        "buckets": n,
        "sum_supply": round(summed, 2),
        "price_range": [
            min((r.get("priceLower", 0) for r in rows), default=None),
            max((r.get("priceUpper", 0) for r in rows), default=None),
        ],
    }
    result["ok"] = all(c["ok"] for c in checks)
    return result


# ---------------------------------------------------------------- 交叉比对

def cross_check(primary: dict, secondary: dict) -> dict:
    """
    比对两个源的总量缺口。缺口长期稳定在 ~9% 属已知口径差异；
    一旦扩大，说明有一方改了统计范围，需要人工确认。
    """
    p = (primary.get("metrics") or {}).get("total_supply")
    s = (secondary.get("metrics") or {}).get("sum_supply")
    if not p or not s:
        return {"comparable": False, "reason": "缺少一方总量，跳过比对"}

    gap = (p - s) / p
    return {
        "comparable": True,
        "primary_total": p,
        "secondary_total": s,
        "gap_abs": round(p - s, 2),
        "gap_pct": round(gap * 100, 2),
        "drifted": gap > BG_GAP_WARN,
        "note": "已知口径差异约 9%，缺口集中在最低价格桶",
    }


# ---------------------------------------------------------------- 输出渲染

def render_text(report: dict) -> str:
    lines = []
    lines.append("URPD 连通性与数据自检")
    lines.append("=" * 58)
    lines.append("时间      %s" % report["generated_at"])
    lines.append("CA 来源   %s" % report["ca_source"])
    lines.append("")

    for key, title in (("primary", "主源 newhedge"), ("secondary", "副源 bgeometrics（参考）")):
        block = report[key]
        mark = "PASS" if block["ok"] else "FAIL"
        lines.append("[%s] %s" % (mark, title))
        lines.append("      %s" % block["url"])
        if block.get("meta"):
            m = block["meta"]
            lines.append(
                "      HTTP %s · %d ms · 第 %d 次尝试"
                % (m.get("http_status"), m.get("elapsed_ms"), m.get("attempts"))
            )
        for c in block["checks"]:
            lines.append("      %s %-34s %s" % ("[ok]  " if c["ok"] else "[fail]", c["name"], c["detail"]))
        if block.get("error"):
            err = block["error"]
            lines.append("      错误: %s" % err.get("message"))
            if err.get("hint"):
                lines.append("      提示: %s" % err["hint"])
        for w in block.get("warnings", []):
            lines.append("      [warn] %s" % w)
        lines.append("")

    x = report.get("cross_check") or {}
    lines.append("交叉比对")
    if x.get("comparable"):
        lines.append(
            "      主源 %.0f ｜ 副源 %.0f ｜ 缺口 %.0f BTC（%.2f%%）"
            % (x["primary_total"], x["secondary_total"], x["gap_abs"], x["gap_pct"])
        )
        lines.append("      %s" % x["note"])
        if x["drifted"]:
            lines.append("      [warn] 缺口超过 %.0f%%，疑似口径漂移" % (BG_GAP_WARN * 100))
    else:
        lines.append("      跳过：%s" % x.get("reason", "n/a"))
    lines.append("")

    lines.append("-" * 58)
    lines.append("结论  %s" % report["verdict"])
    lines.append("退出码 %d" % report["exit_code"])
    return "\n".join(lines)


VERDICTS = {
    EXIT_OK: "主源正常，数据口径与结构符合预期",
    EXIT_PRIMARY_UNREACHABLE: "主源不可用，需排查网络 / 上游变更",
    EXIT_PRIMARY_INVALID: "主源可访问，但数据校验未通过",
    EXIT_SECONDARY_DEGRADED: "主源正常，副源异常（降级，不阻断）",
}


# ---------------------------------------------------------------- 入口

def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="URPD 连通性与数据自检（纯只读，不写任何文件）",
    )
    ap.add_argument("--json", action="store_true", help="输出机器可读 JSON")
    ap.add_argument("--strict", action="store_true", help="副源异常也返回非零退出码")
    ap.add_argument("--timeout", type=float, default=45.0, help="单次请求超时秒数（默认 45）")
    ap.add_argument("--retries", type=int, default=3, help="失败重试次数（默认 3）")
    ap.add_argument("--user-agent", default=DEFAULT_UA, help="自定义 User-Agent")
    ap.add_argument("--skip-secondary", action="store_true", help="跳过副源，仅测主源")
    args = ap.parse_args(argv)

    primary = check_newhedge(timeout=args.timeout, retries=max(1, args.retries), ua=args.user_agent)
    secondary = (
        {"role": "secondary", "source": "bgeometrics", "url": BGEOMETRICS_URL,
         "ok": False, "checks": [], "warnings": ["已按参数跳过"], "metrics": {}}
        if args.skip_secondary
        else check_bgeometrics(timeout=args.timeout, retries=max(1, args.retries), ua=args.user_agent)
    )

    if not primary["ok"]:
        code = primary["exit_code"]
    elif args.skip_secondary or secondary["ok"]:
        code = EXIT_OK
    else:
        # 副源失败：默认降级为 0（不阻断），--strict 下暴露为 3
        code = EXIT_SECONDARY_DEGRADED if args.strict else EXIT_OK

    report = {
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "ca_source": CA_SOURCE,
        "primary": primary,
        "secondary": secondary,
        "cross_check": cross_check(primary, secondary),
        "exit_code": code,
        "verdict": VERDICTS.get(code, "未知"),
    }

    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(render_text(report))
        if code != EXIT_OK:
            print("\n判定为失败，退出码 %d" % code, file=sys.stderr)

    return code


if __name__ == "__main__":
    sys.exit(main())
