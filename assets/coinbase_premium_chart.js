(function (global) {
  'use strict';

  const ANOMALY_ABS_PCT = 0.50;
  const CANDLE_MAX_TS_DIFF_SEC = 60.0;
  const REALTIME_MAX_TS_DIFF_SEC = 10.0;

  const syncRegistry = {
    price: null,
    premium: null,
  };
  let isSyncing = false;
  let ma7ListenerBound = false;

  function isNum(v) {
    return typeof v === 'number' && Number.isFinite(v);
  }

  function parseIsoToMs(isoStr) {
    if (!isoStr || typeof isoStr !== 'string') return null;
    let s = isoStr.trim();
    if (!s) return null;
    const dotIdx = s.indexOf('.');
    if (dotIdx !== -1) {
      const tzIdx = Math.max(s.indexOf('Z', dotIdx), s.indexOf('+', dotIdx), s.indexOf('-', dotIdx));
      const frac = tzIdx === -1 ? s.slice(dotIdx + 1) : s.slice(dotIdx + 1, tzIdx);
      const tz = tzIdx === -1 ? '' : s.slice(tzIdx);
      const msFrac = frac.replace(/\D/g, '').slice(0, 3).padEnd(3, '0');
      s = `${s.slice(0, dotIdx)}.${msFrac}${tz}`;
    }
    const ms = Date.parse(s);
    return Number.isFinite(ms) ? ms : null;
  }

  function fmtUtcToBjt(isoStr, withSeconds = false) {
    if (!isoStr) return '--';
    const ms = parseIsoToMs(isoStr);
    if (ms === null) return String(isoStr);
    const bjt = new Date(ms + 8 * 3600 * 1000);
    const y = bjt.getUTCFullYear();
    const m = String(bjt.getUTCMonth() + 1).padStart(2, '0');
    const day = String(bjt.getUTCDate()).padStart(2, '0');
    const hh = String(bjt.getUTCHours()).padStart(2, '0');
    const mm = String(bjt.getUTCMinutes()).padStart(2, '0');
    const ss = String(bjt.getUTCSeconds()).padStart(2, '0');
    return withSeconds
      ? `${y}-${m}-${day} ${hh}:${mm}:${ss} UTC+8`
      : `${y}-${m}-${day} ${hh}:${mm} UTC+8`;
  }

  function fmtBjtHm(isoStr) {
    const ms = parseIsoToMs(isoStr);
    if (ms === null) return '--:--';
    const bjt = new Date(ms + 8 * 3600 * 1000);
    const hh = String(bjt.getUTCHours()).padStart(2, '0');
    const mm = String(bjt.getUTCMinutes()).padStart(2, '0');
    return `${hh}:${mm}`;
  }

  function fmtAxisLabelBjt(rec, isHourly, compact = false) {
    if (isHourly && rec?.timestamp) {
      const ms = parseIsoToMs(rec.timestamp);
      if (ms !== null) {
        const bjt = new Date(ms + 8 * 3600 * 1000);
        const m = String(bjt.getUTCMonth() + 1).padStart(2, '0');
        const d = String(bjt.getUTCDate()).padStart(2, '0');
        const hh = String(bjt.getUTCHours()).padStart(2, '0');
        return compact ? `${m}/${d} ${hh}h` : `${m}-${d} ${hh}:00`;
      }
      return rec.timestamp.slice(5, 16).replace('T', ' ');
    }
    const dStr = rec?.date || (rec?.timestamp ? rec.timestamp.slice(0, 10) : '--');
    return compact && dStr.length === 10 ? dStr.slice(5) : dStr;
  }

  function fmtUsd(v, digits = 2) {
    if (!isNum(v)) return '--';
    return '$' + v.toLocaleString('en-US', {
      minimumFractionDigits: digits,
      maximumFractionDigits: digits,
    });
  }

  function fmtSignedUsd(v, digits = 2) {
    if (!isNum(v)) return '--';
    const sign = v > 0 ? '+' : v < 0 ? '-' : '';
    return sign + '$' + Math.abs(v).toLocaleString('en-US', {
      minimumFractionDigits: digits,
      maximumFractionDigits: digits,
    });
  }

  function fmtPct(v, digits = 4, showSign = true) {
    if (!isNum(v)) return '--';
    const sign = showSign && v > 0 ? '+' : '';
    return sign + v.toFixed(digits) + '%';
  }

  function evaluatePremiumPair(bnPrice, cbPrice, bnTsMs, cbTsMs, maxDiffSec = CANDLE_MAX_TS_DIFF_SEC) {
    let tsDiffSec = null;
    if (isNum(bnTsMs) && isNum(cbTsMs)) {
      tsDiffSec = Number((Math.abs(cbTsMs - bnTsMs) / 1000).toFixed(3));
    }
    if (!isNum(bnPrice) || !isNum(cbPrice) || bnPrice === 0) {
      return {
        ts_diff_sec: tsDiffSec,
        premium_usd: null,
        premium_pct: null,
        raw_premium_usd: null,
        raw_premium_pct: null,
        is_anomaly: false,
        anomaly_reason: null,
        missing_reason: 'missing_price',
      };
    }
    if (!isNum(tsDiffSec) || tsDiffSec > maxDiffSec) {
      return {
        ts_diff_sec: tsDiffSec,
        premium_usd: null,
        premium_pct: null,
        raw_premium_usd: null,
        raw_premium_pct: null,
        is_anomaly: false,
        anomaly_reason: null,
        missing_reason: 'timestamp_mismatch',
      };
    }
    const rawUsd = Number((cbPrice - bnPrice).toFixed(4));
    const rawPct = Number((((cbPrice - bnPrice) / bnPrice) * 100).toFixed(6));
    if (Math.abs(rawPct) > ANOMALY_ABS_PCT) {
      return {
        ts_diff_sec: tsDiffSec,
        premium_usd: null,
        premium_pct: null,
        raw_premium_usd: rawUsd,
        raw_premium_pct: rawPct,
        is_anomaly: true,
        anomaly_reason: 'abs_premium_gt_0.50pct',
        missing_reason: null,
      };
    }
    return {
      ts_diff_sec: tsDiffSec,
      premium_usd: rawUsd,
      premium_pct: rawPct,
      raw_premium_usd: rawUsd,
      raw_premium_pct: rawPct,
      is_anomaly: false,
      anomaly_reason: null,
      missing_reason: null,
    };
  }

  function normalizePoint(r) {
    if (!r || typeof r !== 'object') {
      return {
        raw: r,
        valid_pct: null,
        valid_usd: null,
        raw_pct: null,
        raw_usd: null,
        is_anomaly: false,
        missing_reason: 'missing_price',
      };
    }
    const flaggedAnomaly = Boolean(r.is_anomaly);
    const rawPct = isNum(r.raw_premium_pct)
      ? r.raw_premium_pct
      : (isNum(r.premium_pct) ? r.premium_pct : null);
    const rawUsd = isNum(r.raw_premium_usd)
      ? r.raw_premium_usd
      : (isNum(r.premium_usd) ? r.premium_usd : null);
    const exceedsThreshold = isNum(rawPct) && Math.abs(rawPct) > ANOMALY_ABS_PCT;
    const isAnomaly = flaggedAnomaly || exceedsThreshold;

    if (isAnomaly) {
      return {
        raw: r,
        valid_pct: null,
        valid_usd: null,
        raw_pct: rawPct,
        raw_usd: rawUsd,
        is_anomaly: true,
        missing_reason: null,
      };
    }

    const validPct = isNum(r.premium_pct) ? r.premium_pct : null;
    const validUsd = isNum(r.premium_usd) ? r.premium_usd : null;
    return {
      raw: r,
      valid_pct: validPct,
      valid_usd: validUsd,
      raw_pct: rawPct,
      raw_usd: rawUsd,
      is_anomaly: false,
      missing_reason: validPct === null ? (r.missing_reason || 'missing_price') : null,
    };
  }

  function computeRolling7DMap(dailyRows) {
    const ma7ByDate = new Map();
    if (!Array.isArray(dailyRows)) return ma7ByDate;
    for (let i = 0; i < dailyRows.length; i++) {
      const dateStr = dailyRows[i]?.date;
      if (!dateStr) continue;
      const start = Math.max(0, i - 6);
      const vals = [];
      for (let j = start; j <= i; j++) {
        const norm = normalizePoint(dailyRows[j]);
        if (isNum(norm.valid_pct)) vals.push(norm.valid_pct);
      }
      ma7ByDate.set(dateStr, vals.length > 0 ? vals.reduce((a, b) => a + b, 0) / vals.length : null);
    }
    return ma7ByDate;
  }

  function sliceByRange(records, rangeVal, isHourly) {
    if (!Array.isArray(records) || records.length === 0) return [];
    if (rangeVal === 'all') return records.slice();
    const days = Number(rangeVal);
    if (!Number.isFinite(days) || days <= 0) return records.slice();
    const last = records[records.length - 1];
    const anchorStr = isHourly ? last.timestamp : last.date;
    const anchorMs = last.timestamp_ms || parseIsoToMs(anchorStr);
    if (!isNum(anchorMs)) {
      return records.slice(-days);
    }
    const cutoffMs = anchorMs - days * 86_400_000;
    return records.filter((r) => {
      const ms = r.timestamp_ms || parseIsoToMs(r.timestamp || r.date);
      return isNum(ms) ? ms >= cutoffMs : true;
    });
  }

  function createHatchPattern(ctx, colorRgb) {
    const pCanvas = document.createElement('canvas');
    pCanvas.width = 10;
    pCanvas.height = 10;
    const pCtx = pCanvas.getContext('2d');
    if (!pCtx) return `rgba(${colorRgb}, 0.55)`;
    pCtx.fillStyle = `rgba(${colorRgb}, 0.24)`;
    pCtx.fillRect(0, 0, 10, 10);
    pCtx.strokeStyle = `rgba(${colorRgb}, 0.85)`;
    pCtx.lineWidth = 1.8;
    pCtx.beginPath();
    pCtx.moveTo(-2, 10);
    pCtx.lineTo(10, -2);
    pCtx.moveTo(0, 12);
    pCtx.lineTo(12, 0);
    pCtx.stroke();
    return ctx.createPattern(pCanvas, 'repeat') || `rgba(${colorRgb}, 0.55)`;
  }

  function getValidatedLiveSnapshot(data) {
    const live = data?._live;
    if (live && isNum(live.premium_pct) && isNum(live.premium_usd) && !live.is_anomaly && !live.missing_reason) {
      return {
        premium_pct: live.premium_pct,
        premium_usd: live.premium_usd,
        ts_utc: live.fetched_at_utc || live.coinbase_time_utc || live.binance_time_utc,
        ts_diff_sec: live.ts_diff_sec,
        source: 'live_browser',
      };
    }
    const snap = data?.coinbase_premium?.realtime_snapshot;
    if (snap && isNum(snap.premium_pct) && isNum(snap.premium_usd) && !snap.is_anomaly && !snap.missing_reason) {
      return {
        premium_pct: snap.premium_pct,
        premium_usd: snap.premium_usd,
        ts_utc: snap.fetched_at_utc || snap.coinbase_ts || snap.binance_ts,
        ts_diff_sec: snap.ts_diff_sec,
        source: 'snapshot_realtime',
      };
    }
    return null;
  }

  function computeStats(data, dailyRows, hourlyRows) {
    const validDaily = [];
    for (const r of dailyRows) {
      const norm = normalizePoint(r);
      if (isNum(norm.valid_pct)) {
        validDaily.push({ row: r, pct: norm.valid_pct, usd: norm.valid_usd });
      }
    }
    const validHourly = [];
    for (const r of hourlyRows) {
      const norm = normalizePoint(r);
      if (isNum(norm.valid_pct)) {
        validHourly.push({ row: r, pct: norm.valid_pct, usd: norm.valid_usd });
      }
    }

    const rt = getValidatedLiveSnapshot(data);
    const latestValidH = validHourly.length ? validHourly[validHourly.length - 1] : null;
    const latestValidD = validDaily.length ? validDaily[validDaily.length - 1] : null;

    let current = null;
    if (rt) {
      current = {
        pct: rt.premium_pct,
        usd: rt.premium_usd,
        ts_utc: rt.ts_utc,
        tag: rt.source === 'live_browser' ? '实时直连' : '实时快照',
        isRealtime: true,
        ts_diff_sec: rt.ts_diff_sec,
      };
    } else if (latestValidH) {
      const hr = latestValidH.row;
      current = {
        pct: latestValidH.pct,
        usd: latestValidH.usd,
        ts_utc: hr.coinbase_ts || hr.binance_ts || hr.timestamp,
        tag: hr.is_intraday ? '盘中整点' : '整点收盘',
        isRealtime: false,
        ts_diff_sec: hr.ts_diff_sec,
      };
    } else if (latestValidD) {
      const dr = latestValidD.row;
      current = {
        pct: latestValidD.pct,
        usd: latestValidD.usd,
        ts_utc: dr.coinbase_ts || dr.binance_ts || (dr.date ? `${dr.date}T00:00:00Z` : null),
        tag: dr.is_intraday ? '日线盘中' : '日线收盘',
        isRealtime: false,
        ts_diff_sec: dr.ts_diff_sec,
      };
    }

    // 24h average from valid non-anomaly hourly points
    let avg24h = null;
    let avg24hCount = 0;
    if (validHourly.length > 0) {
      const lastH = validHourly[validHourly.length - 1].row;
      const anchorMs = parseIsoToMs(lastH.timestamp);
      const h24 = isNum(anchorMs)
        ? validHourly.filter((x) => {
            const ms = parseIsoToMs(x.row.timestamp);
            return isNum(ms) && ms > anchorMs - 24 * 3600 * 1000;
          })
        : validHourly.slice(-24);
      if (h24.length > 0) {
        avg24h = h24.reduce((s, x) => s + x.pct, 0) / h24.length;
        avg24hCount = h24.length;
      }
    }

    const tail7 = validDaily.slice(-7);
    const avg7d = tail7.length ? tail7.reduce((s, x) => s + x.pct, 0) / tail7.length : null;

    const tail30 = validDaily.slice(-30);
    const avg30d = tail30.length ? tail30.reduce((s, x) => s + x.pct, 0) / tail30.length : null;

    const tail180 = validDaily.slice(-180);
    let percentile180d = null;
    let percentileCount = tail180.length;
    const refPct = current ? current.pct : (latestValidD ? latestValidD.pct : null);
    if (isNum(refPct) && tail180.length > 0) {
      const belowCount = tail180.filter((x) => x.pct < refPct).length;
      percentile180d = (belowCount / tail180.length) * 100;
    }

    let streakDays = 0;
    let streakSign = null;
    if (validDaily.length > 0) {
      streakSign = validDaily[validDaily.length - 1].pct >= 0 ? 'pos' : 'neg';
      for (let i = validDaily.length - 1; i >= 0; i--) {
        const s = validDaily[i].pct >= 0 ? 'pos' : 'neg';
        if (s === streakSign) streakDays++;
        else break;
      }
    }

    const asOfUtc = current?.ts_utc || data?.metadata?.generated_at_utc || null;

    return {
      current,
      avg24h,
      avg24hCount,
      avg7d,
      avg7dCount: tail7.length,
      avg30d,
      avg30dCount: tail30.length,
      percentile180d,
      percentileCount,
      streakDays,
      streakSign,
      asOfUtc,
    };
  }

  function renderStatsStrip(stats) {
    const el = document.getElementById('premStatsStrip');
    if (!el) return;

    const cur = stats.current;
    const curVal = cur ? fmtPct(cur.pct, 4, true) : '--';
    const curCls = cur ? (cur.pct >= 0 ? 'pos' : 'neg') : '';
    const curSub = cur
      ? `价差 ${fmtSignedUsd(cur.usd, 2)}${isNum(cur.ts_diff_sec) ? ` · 时差 ${cur.ts_diff_sec.toFixed(1)}s` : ''}`
      : '暂无有效快照';
    const curTag = cur ? cur.tag : '缺失';
    const curTagCls = cur?.isRealtime ? 'live' : 'hourly';

    const avg24Cls = isNum(stats.avg24h) ? (stats.avg24h >= 0 ? 'pos' : 'neg') : '';
    const avg7Cls = isNum(stats.avg7d) ? (stats.avg7d >= 0 ? 'pos' : 'neg') : '';
    const avg30Cls = isNum(stats.avg30d) ? (stats.avg30d >= 0 ? 'pos' : 'neg') : '';

    const pctText = isNum(stats.percentile180d) ? `${stats.percentile180d.toFixed(1)}%` : '--';
    const pctSub = stats.percentileCount > 0
      ? `高于近 ${stats.percentileCount} 天中 ${pctText} 的天数`
      : '样本不足';

    const streakText = stats.streakDays > 0
      ? `连续${stats.streakSign === 'pos' ? '正' : '负'}溢价 ${stats.streakDays} 天`
      : '--';
    const streakCls = stats.streakSign === 'pos' ? 'pos' : (stats.streakSign === 'neg' ? 'neg' : '');
    const asOfShort = stats.asOfUtc ? fmtUtcToBjt(stats.asOfUtc, true) : '--';

    el.innerHTML = `
      <div class="prem-stat-card">
        <div class="prem-stat-head">
          <span>当前实时溢价</span>
          <span class="prem-stat-tag ${curTagCls}">${curTag}</span>
        </div>
        <div class="prem-stat-val num ${curCls}">${curVal}</div>
        <div class="prem-stat-sub num">${curSub}</div>
      </div>
      <div class="prem-stat-card">
        <div class="prem-stat-head">
          <span>24 小时均值</span>
          <span class="prem-stat-tag">${stats.avg24hCount || 0}h</span>
        </div>
        <div class="prem-stat-val num ${avg24Cls}">${fmtPct(stats.avg24h, 4, true)}</div>
        <div class="prem-stat-sub">已剔除异常与缺失点</div>
      </div>
      <div class="prem-stat-card">
        <div class="prem-stat-head">
          <span>7 日均值</span>
          <span class="prem-stat-tag">${stats.avg7dCount || 0}d</span>
        </div>
        <div class="prem-stat-val num ${avg7Cls}">${fmtPct(stats.avg7d, 4, true)}</div>
        <div class="prem-stat-sub">7 日滚动趋势参考</div>
      </div>
      <div class="prem-stat-card">
        <div class="prem-stat-head">
          <span>30 日均值</span>
          <span class="prem-stat-tag">${stats.avg30dCount || 0}d</span>
        </div>
        <div class="prem-stat-val num ${avg30Cls}">${fmtPct(stats.avg30d, 4, true)}</div>
        <div class="prem-stat-sub">月度均值水平</div>
      </div>
      <div class="prem-stat-card">
        <div class="prem-stat-head">
          <span>180 日百分位</span>
          <span class="prem-stat-tag">${stats.percentileCount || 0}d</span>
        </div>
        <div class="prem-stat-val num">${pctText}</div>
        <div class="prem-stat-sub">${pctSub}</div>
      </div>
      <div class="prem-stat-card">
        <div class="prem-stat-head">
          <span>连续正/负天数</span>
          <span class="prem-stat-tag">日线</span>
        </div>
        <div class="prem-stat-val num ${streakCls}">${streakText}</div>
        <div class="prem-stat-sub num">截至 ${asOfShort}</div>
      </div>
    `;
  }

  function renderModeBanner(rows, isHourly, stats, anomalyCount, mismatchCount) {
    const el = document.getElementById('premModeBanner');
    if (!el) return;
    const latestRow = rows.length ? rows[rows.length - 1] : null;
    const rt = stats.current;
    let badgeClass = 'prem-mode-badge';
    let badgeText = '已收盘口径';

    if (isHourly) {
      if (latestRow?.price_source === 'realtime_snapshot' || (rt?.isRealtime && latestRow?.is_intraday)) {
        badgeClass += ' intraday';
        const tsRef = rt?.ts_utc || latestRow?.coinbase_ts || latestRow?.timestamp;
        badgeText = `最新柱含实时快照 · 截至 ${fmtUtcToBjt(tsRef, true)}`;
      } else {
        badgeClass += ' hourly';
        const tsRef = latestRow?.coinbase_ts || latestRow?.timestamp;
        badgeText = `整点值，截至 ${fmtBjtHm(tsRef)} UTC+8`;
      }
    } else if (latestRow?.is_intraday) {
      badgeClass += ' intraday';
      const tsRef = rt?.ts_utc || latestRow?.coinbase_ts || stats.asOfUtc;
      badgeText = rt?.isRealtime
        ? `当日未收盘柱(斜纹=盘中实时快照)，截至 ${fmtUtcToBjt(tsRef, true)}`
        : `当日未收盘柱(斜纹=整点值，截至 ${fmtBjtHm(tsRef)} UTC+8)`;
    } else if (latestRow) {
      badgeText = `日线收盘值 · 截至 ${latestRow.date} (UTC 00:00 换日)`;
    }

    const guardNotes = [];
    if (anomalyCount > 0) guardNotes.push(`已剔除异常点 ${anomalyCount} 个(|溢价|>0.50%)`);
    if (mismatchCount > 0) guardNotes.push(`时差超限缺失 ${mismatchCount} 个`);

    el.innerHTML = `
      <div class="prem-meta-left">
        <span class="${badgeClass} num">${badgeText}</span>
        ${guardNotes.length ? `<span class="num" style="color:#fbbf24;">${guardNotes.join(' · ')}</span>` : ''}
      </div>
      <div class="num">数据截至: ${fmtUtcToBjt(stats.asOfUtc, true)}</div>
    `;
  }

  function renderLegend(state, rerenderFn) {
    const el = document.getElementById('premLegend');
    if (!el) return;
    const ma7On = state.ui.premShowMa7 !== false;
    el.innerHTML = `
      <div class="prem-legend-items">
        <span class="prem-legend-item"><span class="prem-swatch-bar prem-swatch-pos"></span>正溢价</span>
        <span class="prem-legend-item"><span class="prem-swatch-bar prem-swatch-neg"></span>负溢价</span>
        <span class="prem-legend-item"><span class="prem-swatch-price"></span>BTC 价格 (Binance BTCUSDT 收盘价)</span>
        <button type="button" class="prem-legend-toggle${ma7On ? '' : ' off'}" id="premToggleMa7" aria-pressed="${ma7On}">
          <span class="prem-swatch-ma7"></span>7 日均值
        </button>
      </div>
      <div class="prem-legend-hints">
        <span class="prem-hint-chip"><span class="prem-swatch-hatch"></span>斜纹=盘中未收盘</span>
        <span class="prem-hint-chip"><span class="prem-swatch-anom">!</span>异常(&gt;0.50%)已剔除</span>
      </div>
    `;
    if (!ma7ListenerBound) {
      el.addEventListener('click', (e) => {
        const btn = e.target.closest('#premToggleMa7');
        if (!btn) return;
        state.ui.premShowMa7 = !(state.ui.premShowMa7 !== false);
        if (state.raw) rerenderFn(state.raw, state);
      });
      ma7ListenerBound = true;
    }
  }

  const premiumRefLinesPlugin = {
    id: 'premiumRefLines',
    afterDatasetsDraw(chart, args, opts) {
      const yScale = chart.scales.y;
      const xScale = chart.scales.x;
      const area = chart.chartArea;
      if (!yScale || !xScale || !area) return;
      const ctx = chart.ctx;
      ctx.save();

      // 1. Bold 0.00% baseline
      if (0 >= yScale.min && 0 <= yScale.max) {
        const y0 = yScale.getPixelForValue(0);
        ctx.beginPath();
        ctx.setLineDash([]);
        ctx.lineWidth = 2;
        ctx.strokeStyle = 'rgba(226, 232, 240, 0.72)';
        ctx.moveTo(area.left, y0);
        ctx.lineTo(area.right, y0);
        ctx.stroke();
      }

      // 2. +/- 0.10% dashed attention lines
      [0.10, -0.10].forEach((val, idx) => {
        if (val < yScale.min || val > yScale.max) return;
        const yPx = yScale.getPixelForValue(val);
        ctx.beginPath();
        ctx.setLineDash([4, 4]);
        ctx.lineWidth = 1.1;
        ctx.strokeStyle = val > 0 ? 'rgba(16, 185, 129, 0.45)' : 'rgba(239, 68, 68, 0.45)';
        ctx.moveTo(area.left, yPx);
        ctx.lineTo(area.right, yPx);
        ctx.stroke();

        const tagText = idx === 0 ? '+0.10% 关注线' : '-0.10% 关注线';
        ctx.font = '600 9.5px ui-monospace, monospace';
        const textW = ctx.measureText(tagText).width + 8;
        ctx.fillStyle = 'rgba(15, 23, 42, 0.85)';
        ctx.fillRect(area.left + 4, yPx - 8, textW, 15);
        ctx.fillStyle = val > 0 ? 'rgba(110, 231, 183, 0.92)' : 'rgba(252, 165, 165, 0.92)';
        ctx.textBaseline = 'middle';
        ctx.fillText(tagText, area.left + 8, yPx);
      });

      // 3. Draw '!' inside anomaly markers
      const anomMeta = chart.getDatasetMeta(3);
      if (anomMeta && Array.isArray(anomMeta.data)) {
        ctx.font = '800 9px ui-monospace, monospace';
        ctx.textAlign = 'center';
        ctx.textBaseline = 'middle';
        ctx.fillStyle = '#fbbf24';
        anomMeta.data.forEach((pt, i) => {
          const val = chart.data.datasets[3]?.data?.[i];
          if (!isNum(val) || !pt || pt.skip) return;
          ctx.fillText('!', pt.x, pt.y + 0.5);
        });
      }

      // 4. Draw '盘中' tag above intraday unclosed daily bar
      const intradayIdx = opts?.intradayIndex;
      if (Number.isInteger(intradayIdx) && intradayIdx >= 0) {
        const barMeta = chart.getDatasetMeta(0);
        const barEl = barMeta?.data?.[intradayIdx];
        if (barEl && isNum(barEl.x) && isNum(barEl.y)) {
          const y0 = yScale.getPixelForValue(0);
          const isUp = barEl.y <= y0;
          const labelY = isUp
            ? Math.max(area.top + 10, barEl.y - 11)
            : Math.min(area.bottom - 10, barEl.y + 11);
          const labelX = Math.min(area.right - 16, Math.max(area.left + 16, barEl.x));
          ctx.font = '600 9.5px -apple-system, BlinkMacSystemFont, sans-serif';
          const tw = ctx.measureText('盘中').width + 6;
          ctx.fillStyle = 'rgba(15, 23, 42, 0.9)';
          ctx.fillRect(labelX - tw / 2, labelY - 7, tw, 14);
          ctx.strokeStyle = 'rgba(56, 189, 248, 0.6)';
          ctx.setLineDash([]);
          ctx.lineWidth = 1;
          ctx.strokeRect(labelX - tw / 2, labelY - 7, tw, 14);
          ctx.fillStyle = '#7dd3fc';
          ctx.textAlign = 'center';
          ctx.textBaseline = 'middle';
          ctx.fillText('盘中', labelX, labelY);
        }
      }

      ctx.restore();
    },
  };

  const syncCrosshairPlugin = {
    id: 'syncCrosshair',
    afterDatasetsDraw(chart) {
      const idx = chart._syncHoverIndex;
      if (!Number.isInteger(idx) || idx < 0) return;
      const xScale = chart.scales.x;
      const area = chart.chartArea;
      if (!xScale || !area) return;
      const xPx = xScale.getPixelForValue(idx);
      if (!isNum(xPx) || xPx < area.left || xPx > area.right) return;
      const ctx = chart.ctx;
      ctx.save();
      ctx.beginPath();
      ctx.setLineDash([4, 3]);
      ctx.lineWidth = 1.2;
      ctx.strokeStyle = 'rgba(148, 163, 184, 0.78)';
      ctx.moveTo(xPx, area.top);
      ctx.lineTo(xPx, area.bottom);
      ctx.stroke();
      ctx.restore();
    },
  };

  function findSyncedIndex(sourceKey, sourceGran, targetReg) {
    if (!targetReg || !targetReg.keys.length || !sourceKey) return -1;
    const exactIdx = targetReg.keys.indexOf(sourceKey);
    if (exactIdx !== -1) return exactIdx;

    if (sourceGran === 'hourly' && targetReg.granularity === 'daily') {
      return targetReg.keys.indexOf(sourceKey.slice(0, 10));
    }
    if (sourceGran === 'daily' && targetReg.granularity === 'hourly') {
      const prefix = sourceKey.slice(0, 10);
      for (let i = targetReg.keys.length - 1; i >= 0; i--) {
        if (targetReg.keys[i].startsWith(prefix)) return i;
      }
    }
    return -1;
  }

  function applyCrosshairToTarget(targetReg, idx) {
    if (!targetReg || !targetReg.chart || !targetReg.chart.ctx) return;
    const chart = targetReg.chart;
    if (idx < 0) {
      if (chart._syncHoverIndex !== -1) {
        chart._syncHoverIndex = -1;
        chart.setActiveElements([]);
        chart.tooltip?.setActiveElements([], { x: 0, y: 0 });
        chart.update('none');
      }
      return;
    }
    if (chart._syncHoverIndex === idx) return;
    chart._syncHoverIndex = idx;

    const activeEls = [];
    chart.data.datasets.forEach((ds, dsIdx) => {
      if (chart.isDatasetVisible(dsIdx)) {
        const meta = chart.getDatasetMeta(dsIdx);
        const pt = meta?.data?.[idx];
        if (pt && !pt.skip && isNum(ds.data?.[idx])) {
          activeEls.push({ datasetIndex: dsIdx, index: idx });
        }
      }
    });
    chart.setActiveElements(activeEls);
    if (activeEls.length > 0) {
      const firstPt = chart.getDatasetMeta(activeEls[0].datasetIndex).data[idx];
      chart.tooltip?.setActiveElements(activeEls, { x: firstPt.x, y: firstPt.y });
    }
    chart.update('none');
  }

  function registerChart(name, chart, keys, granularity) {
    syncRegistry[name] = { chart, keys, granularity };
    if (chart) chart._syncHoverIndex = -1;
  }

  function handleChartHover(sourceName, chart, elements) {
    if (isSyncing) return;
    const sourceReg = syncRegistry[sourceName];
    const targetName = sourceName === 'price' ? 'premium' : 'price';
    const targetReg = syncRegistry[targetName];
    if (!sourceReg || !targetReg || !targetReg.chart) return;

    const activeIdx = elements && elements.length > 0 ? elements[0].index : -1;
    if (chart) chart._syncHoverIndex = activeIdx;
    const sourceKey = activeIdx >= 0 ? sourceReg.keys[activeIdx] : null;
    const targetIdx = sourceKey ? findSyncedIndex(sourceKey, sourceReg.granularity, targetReg) : -1;

    isSyncing = true;
    try {
      applyCrosshairToTarget(targetReg, targetIdx);
    } finally {
      isSyncing = false;
    }
  }

  function clearSync(sourceName) {
    if (isSyncing) return;
    isSyncing = true;
    try {
      const selfReg = syncRegistry[sourceName];
      if (selfReg?.chart) {
        selfReg.chart._syncHoverIndex = -1;
        selfReg.chart.update('none');
      }
      const targetName = sourceName === 'price' ? 'premium' : 'price';
      applyCrosshairToTarget(syncRegistry[targetName], -1);
    } finally {
      isSyncing = false;
    }
  }

  function updateHourlyRangeButtons(rawHourly, state) {
    const rangeBtns = document.querySelectorAll('#premRange button[data-val]');
    const isHourly = state.ui.premGranularity === 'hourly';
    if (!isHourly) {
      rangeBtns.forEach((btn) => {
        btn.disabled = false;
        btn.removeAttribute('title');
      });
      return;
    }

    let hourlySpanDays = 0;
    if (rawHourly.length > 0) {
      const firstMs = rawHourly[0].timestamp_ms || parseIsoToMs(rawHourly[0].timestamp || rawHourly[0].date);
      const lastMs = rawHourly[rawHourly.length - 1].timestamp_ms || parseIsoToMs(
        rawHourly[rawHourly.length - 1].timestamp || rawHourly[rawHourly.length - 1].date
      );
      if (isNum(firstMs) && isNum(lastMs) && lastMs >= firstMs) {
        hourlySpanDays = (lastMs - firstMs) / 86_400_000;
      }
    }

    const maxAvailDays = Math.max(1, Math.ceil(hourlySpanDays));
    rangeBtns.forEach((btn) => {
      const val = btn.dataset.val;
      if (val !== 'all' && Number(val) > maxAvailDays) {
        btn.disabled = true;
        btn.title = `小时线仅覆盖最近 ${hourlySpanDays.toFixed(1)} 天，超范围窗口已禁用`;
      } else {
        btn.disabled = false;
        btn.removeAttribute('title');
      }
    });

    const activeBtn = document.querySelector('#premRange button.active');
    if (activeBtn && activeBtn.disabled) {
      const btn7 = document.querySelector('#premRange button[data-val="7"]');
      const fallbackVal = btn7 && !btn7.disabled ? '7' : 'all';
      state.ui.premRange = fallbackVal;
      rangeBtns.forEach((b) => b.classList.toggle('active', b.dataset.val === fallbackVal));
    }
  }

  function render(data, state) {
    if (state.charts.premium) {
      if (typeof state.charts.premium.destroy === 'function') {
        state.charts.premium.destroy();
      }
      state.charts.premium = null;
    }
    if (typeof global.Chart !== 'function') return;

    const isHourly = state.ui.premGranularity === 'hourly';
    const rawDaily = Array.isArray(data?.coinbase_premium?.daily) ? data.coinbase_premium.daily : [];
    const rawHourly = Array.isArray(data?.coinbase_premium?.hourly) ? data.coinbase_premium.hourly : [];
    updateHourlyRangeButtons(rawHourly, state);

    const ma7ByDate = computeRolling7DMap(rawDaily);
    const stats = computeStats(data, rawDaily, rawHourly);
    renderStatsStrip(stats);
    renderLegend(state, render);

    const raw = isHourly ? rawHourly : rawDaily;
    const rows = sliceByRange(raw, state.ui.premRange, isHourly);

    const noteEl = document.getElementById('premNote');
    if (noteEl) {
      if (isHourly && rawHourly.length > 0) {
        const startBjt = fmtUtcToBjt(rawHourly[0].timestamp, false);
        const endBjt = fmtUtcToBjt(rawHourly[rawHourly.length - 1].timestamp, false);
        noteEl.textContent = `小时线仅保留最近 7 天（${startBjt} ~ ${endBjt}），超范围按钮已自动置灰；时间已统一换算为 UTC+8。`;
      } else {
        noteEl.textContent = '';
      }
    }

    const emptyEl = document.getElementById('emptyPremium');
    if (rows.length === 0) {
      renderModeBanner([], isHourly, stats, 0, 0);
      if (emptyEl) {
        emptyEl.textContent = `暂无${isHourly ? '小时线' : '日线'}溢价数据`;
        emptyEl.classList.add('visible');
      }
      registerChart('premium', null, [], isHourly ? 'hourly' : 'daily');
      return;
    }
    if (emptyEl) emptyEl.classList.remove('visible');

    // Align BTC Price series from the exact same Binance BTCUSDT sequence as Chart A
    const bnPriceList = data?.btc_price?.binance?.[isHourly ? 'hourly' : 'daily'] || [];
    const bnPriceMap = new Map(
      bnPriceList.map((r) => [isHourly ? r.timestamp : r.date, r.close])
    );

    const isNarrow = global.innerWidth <= 520;
    const labels = rows.map((r) => fmtAxisLabelBjt(r, isHourly, isNarrow));
    const keys = rows.map((r) => (isHourly ? r.timestamp : r.date));
    const norms = rows.map((r) => normalizePoint(r));

    const anomalyCount = norms.filter((n) => n.is_anomaly).length;
    const mismatchCount = norms.filter((n) => n.missing_reason === 'timestamp_mismatch').length;
    renderModeBanner(rows, isHourly, stats, anomalyCount, mismatchCount);

    const barValues = norms.map((n) => n.valid_pct);
    const ma7Values = rows.map((r) => {
      const d = r.date || (r.timestamp ? r.timestamp.slice(0, 10) : null);
      const val = d ? ma7ByDate.get(d) : null;
      return isNum(val) ? Number(val.toFixed(6)) : null;
    });
    const btcPrices = rows.map((r) => {
      const k = isHourly ? r.timestamp : r.date;
      const p = bnPriceMap.has(k) ? bnPriceMap.get(k) : r.binance_close;
      return isNum(p) ? p : null;
    });

    // Symmetric left Y-axis bound (at least +/- 0.25%, NEVER stretched by anomaly points!)
    const showMa7 = state.ui.premShowMa7 !== false;
    let maxAbs = 0;
    barValues.forEach((v) => {
      if (isNum(v)) maxAbs = Math.max(maxAbs, Math.abs(v));
    });
    if (showMa7) {
      ma7Values.forEach((v) => {
        if (isNum(v)) maxAbs = Math.max(maxAbs, Math.abs(v));
      });
    }
    let yLimit = Math.max(0.25, Math.ceil((maxAbs * 1.15) / 0.05) * 0.05);
    yLimit = Math.min(0.50, Number(yLimit.toFixed(2)));
    const yStep = yLimit >= 0.30 && isNarrow ? 0.10 : 0.05;

    const anomalyMarkers = norms.map((n) => {
      if (!n.is_anomaly || !isNum(n.raw_pct)) return null;
      const sign = n.raw_pct >= 0 ? 1 : -1;
      return Number((sign * yLimit * 0.88).toFixed(4));
    });

    const canvas = document.getElementById('chartPremium');
    const ctx = canvas.getContext('2d');
    const hatchPos = createHatchPattern(ctx, '16, 185, 129');
    const hatchNeg = createHatchPattern(ctx, '239, 68, 68');

    const intradayIdx = !isHourly ? rows.findIndex((r) => Boolean(r.is_intraday)) : -1;
    const barColors = norms.map((n, i) => {
      if (!isNum(n.valid_pct)) return 'transparent';
      const isPos = n.valid_pct >= 0;
      if (!isHourly && rows[i]?.is_intraday) {
        return isPos ? hatchPos : hatchNeg;
      }
      return isPos ? 'rgba(16, 185, 129, 0.85)' : 'rgba(239, 68, 68, 0.85)';
    });
    const barBorderColors = norms.map((n, i) => {
      if (!isNum(n.valid_pct)) return 'transparent';
      if (!isHourly && rows[i]?.is_intraday) {
        return n.valid_pct >= 0 ? 'rgba(52, 211, 153, 0.95)' : 'rgba(248, 113, 113, 0.95)';
      }
      return 'transparent';
    });
    const barBorderWidths = norms.map((n, i) => (!isHourly && rows[i]?.is_intraday && isNum(n.valid_pct) ? 1.2 : 0));

    const chart = new global.Chart(ctx, {
      type: 'bar',
      data: {
        labels,
        datasets: [
          {
            label: 'Coinbase 溢价率 (%)',
            type: 'bar',
            yAxisID: 'y',
            data: barValues,
            backgroundColor: barColors,
            borderColor: barBorderColors,
            borderWidth: barBorderWidths,
            borderRadius: 2,
            barPercentage: 0.78,
            categoryPercentage: 0.86,
            order: 3,
          },
          {
            label: '7 日均值 (%)',
            type: 'line',
            yAxisID: 'y',
            data: ma7Values,
            borderColor: '#facc15',
            backgroundColor: '#facc15',
            borderWidth: 1.6,
            pointRadius: 0,
            pointHoverRadius: 3.5,
            tension: 0.2,
            fill: false,
            spanGaps: true,
            hidden: !showMa7,
            order: 2,
          },
          {
            label: 'BTC 价格 (Binance BTCUSDT)',
            type: 'line',
            yAxisID: 'yPrice',
            data: btcPrices,
            borderColor: '#f8fafc',
            backgroundColor: '#f8fafc',
            borderWidth: 1.6,
            pointRadius: 0,
            pointHoverRadius: 4,
            tension: 0.15,
            fill: false,
            spanGaps: true,
            order: 1,
          },
          {
            label: '疑似异常点',
            type: 'line',
            yAxisID: 'y',
            data: anomalyMarkers,
            showLine: false,
            pointStyle: 'circle',
            pointRadius: 6,
            pointHoverRadius: 7.5,
            pointBackgroundColor: '#090d16',
            pointBorderColor: '#f59e0b',
            pointBorderWidth: 2,
            order: 0,
          },
        ],
      },
      options: {
        responsive: true,
        maintainAspectRatio: false,
        interaction: { mode: 'index', intersect: false },
        onHover(event, elements, chartInstance) {
          handleChartHover('premium', chartInstance, elements);
        },
        plugins: {
          legend: { display: false },
          zoom: { zoom: { wheel: { enabled: true, speed: 0.08 }, pinch: { enabled: true }, mode: 'x' },
                  pan: { enabled: true, mode: 'x' },
                  limits: { x: { minRange: 7 } } },
          premiumRefLines: { intradayIndex: intradayIdx },
          tooltip: {
            backgroundColor: '#0f172a',
            borderColor: '#334155',
            borderWidth: 1,
            padding: 10,
            callbacks: {
              title(items) {
                const idx = items[0]?.dataIndex;
                if (idx === undefined) return '';
                const r = rows[idx];
                if (!r) return '';
                if (isHourly) {
                  return `${fmtUtcToBjt(r.timestamp, false)} (${r.is_intraday ? '当前小时' : '整点收盘'})`;
                }
                if (r.is_intraday) {
                  const tsRef = stats.current?.ts_utc || r.coinbase_ts || r.binance_ts;
                  return `${r.date} (盘中未收盘 · 截至 ${fmtUtcToBjt(tsRef, true)})`;
                }
                return `${r.date} (UTC 日线 · 已收盘)`;
              },
              label() {
                return null;
              },
              afterBody(items) {
                const idx = items[0]?.dataIndex;
                if (idx === undefined) return [];
                const r = rows[idx];
                const norm = norms[idx];
                if (!r || !norm) return [];
                const lines = [];

                if (norm.is_anomaly) {
                  lines.push('⚠ 疑似数据异常，已剔除 (|溢价| > 0.50%)');
                  lines.push(`原始溢价: ${fmtPct(norm.raw_pct, 4, true)} (${fmtSignedUsd(norm.raw_usd, 2)})`);
                } else if (norm.missing_reason === 'timestamp_mismatch') {
                  const diffTxt = isNum(r.ts_diff_sec) ? `${r.ts_diff_sec.toFixed(1)}s` : '--';
                  lines.push(`数据缺失：两侧时间戳差超限 (${diffTxt})`);
                } else if (!isNum(norm.valid_pct)) {
                  lines.push('数据缺失 (null)');
                } else {
                  lines.push(`溢价率: ${fmtPct(norm.valid_pct, 4, true)} (${fmtSignedUsd(norm.valid_usd, 2)})`);
                }

                lines.push(`Coinbase BTC-USD: ${fmtUsd(r.coinbase_close, 2)}`);
                lines.push(`Binance BTC-USDT: ${fmtUsd(r.binance_close, 2)}`);
                lines.push(`BTC 价格 (Binance 收盘): ${fmtUsd(btcPrices[idx], 2)}`);
                lines.push(`7 日均值: ${isNum(ma7Values[idx]) ? fmtPct(ma7Values[idx], 4, true) : '--'}`);

                if (r.coinbase_ts || r.binance_ts) {
                  const diffTxt = isNum(r.ts_diff_sec) ? ` (差 ${r.ts_diff_sec.toFixed(1)}s)` : '';
                  lines.push(`时间戳: CB ${fmtBjtHm(r.coinbase_ts)} / BN ${fmtBjtHm(r.binance_ts)} UTC+8${diffTxt}`);
                }

                if (!isHourly) {
                  if (isNum(r.intraday_high_premium_pct) || isNum(r.intraday_low_premium_pct)) {
                    lines.push(
                      `日内最高/最低溢价: ${fmtPct(r.intraday_high_premium_pct, 4, true)} / ${fmtPct(r.intraday_low_premium_pct, 4, true)}`
                    );
                  } else {
                    lines.push('日内最高/最低溢价: null (超出 7 天小时线保留期)');
                  }
                  const caliber = r.is_intraday
                    ? (r.price_source === 'realtime_snapshot' ? '盘中最新值 (实时快照)' : '盘中最新值 (整点/K线)')
                    : '收盘值';
                  lines.push(`柱体口径: ${caliber}`);
                }
                return lines;
              },
            },
          },
        },
        scales: {
          x: {
            ticks: {
              color: '#94a3b8',
              maxRotation: 0,
              autoSkip: true,
              maxTicksLimit: isNarrow ? 5 : 8,
              font: { size: isNarrow ? 10 : 11 },
            },
            grid: { color: 'rgba(31, 41, 55, 0.45)' },
          },
          y: {
            position: 'left',
            min: -yLimit,
            max: yLimit,
            ticks: {
              stepSize: yStep,
              color: '#94a3b8',
              font: { size: isNarrow ? 10 : 11 },
              callback: (v) => `${Number(v) > 0 ? '+' : ''}${Number(v).toFixed(2)}%`,
            },
            grid: { color: 'rgba(31, 41, 55, 0.5)' },
          },
          yPrice: {
            position: 'right',
            ticks: {
              color: '#cbd5e1',
              maxTicksLimit: isNarrow ? 5 : 6,
              font: { size: isNarrow ? 10 : 11 },
              callback: (v) => (isNarrow ? `$${(Number(v) / 1000).toFixed(0)}k` : `$${Number(v).toLocaleString('en-US')}`),
            },
            grid: { drawOnChartArea: false },
          },
        },
      },
      plugins: [premiumRefLinesPlugin, syncCrosshairPlugin],
    });

    state.charts.premium = chart;
    registerChart('premium', chart, keys, isHourly ? 'hourly' : 'daily');
    if (!canvas.dataset.zoomResetBound) {
      canvas.addEventListener('dblclick', () => { if (chart.resetZoom) chart.resetZoom(); });
      canvas.dataset.zoomResetBound = '1';
    }
    if (!canvas.dataset.syncLeaveBound) {
      canvas.addEventListener('mouseleave', () => clearSync('premium'));
      canvas.dataset.syncLeaveBound = '1';
    }
  }

  global.BtcPremiumChart = {
    ANOMALY_ABS_PCT,
    CANDLE_MAX_TS_DIFF_SEC,
    REALTIME_MAX_TS_DIFF_SEC,
    parseIsoToMs,
    fmtUtcToBjt,
    evaluatePremiumPair,
    normalizePoint,
    syncCrosshairPlugin,
    registerChart,
    handleChartHover,
    clearSync,
    render,
  };
})(window);
