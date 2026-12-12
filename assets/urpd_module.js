(() => {
  'use strict';

  const sectionEl = document.getElementById('urpdSection');
  if (!sectionEl) return;

  const LOG5K = Math.log10(5000);
  const LOG500K = Math.log10(500000);

  const uState = {
    daily: null,
    history: null,
    selectedDate: null,
    distRange: 'focus', // 'focus' | 'market' | 'all'
    distScale: 'linear', // 'linear' | 'log'
    distChart: null,
    hmRange: 'ALL', // '1Y' | '2Y' | '4Y' | 'ALL'
    stitchedCount: 0,
    lines: {
      price: true,
      trueMean: true,
      sth: true,
    },
    view: {
      startDateIdx: 0,
      endDateIdx: 0,
      minPriceIdx: 0,
      maxPriceIdx: 0,
    },
    drag: {
      active: false,
      startX: 0,
      startY: 0,
      startView: null,
    },
    hover: {
      inside: false,
      x: 0,
      y: 0,
      di: -1,
      pi: -1,
    },
    plotRect: { left: 14, top: 14, right: 0, bottom: 0, width: 0, height: 0 },
    offscreenCanvas: null,
    offscreenKey: '',
    lut: null,
  };

  // Build 256-step RGB LUT matching colorbar (#172554 -> #0e7490 -> #10b981 -> #f59e0b -> #f97316 -> #fef08a)
  function buildColorLUT() {
    const stops = [
      [0.00, 23, 37, 84],
      [0.25, 14, 116, 144],
      [0.50, 16, 185, 129],
      [0.75, 245, 158, 11],
      [0.90, 249, 115, 22],
      [1.00, 254, 240, 138],
    ];
    const lut = new Uint8Array(256 * 3);
    for (let i = 0; i < 256; i++) {
      const t = i / 255;
      let s0 = stops[0];
      let s1 = stops[stops.length - 1];
      for (let k = 0; k < stops.length - 1; k++) {
        if (t >= stops[k][0] && t <= stops[k + 1][0]) {
          s0 = stops[k];
          s1 = stops[k + 1];
          break;
        }
      }
      const span = s1[0] - s0[0] || 1;
      const f = (t - s0[0]) / span;
      lut[i * 3 + 0] = Math.round(s0[1] + (s1[1] - s0[1]) * f);
      lut[i * 3 + 1] = Math.round(s0[2] + (s1[2] - s0[2]) * f);
      lut[i * 3 + 2] = Math.round(s0[3] + (s1[3] - s0[3]) * f);
    }
    return lut;
  }

  uState.lut = buildColorLUT();

  function fmtUSD(v, decimals = 0) {
    if (v === null || v === undefined || !Number.isFinite(v)) return '--';
    return '$' + Number(v).toLocaleString('en-US', {
      minimumFractionDigits: decimals,
      maximumFractionDigits: decimals,
    });
  }

  function fmtBTC(v, decimals = 0) {
    if (v === null || v === undefined || !Number.isFinite(v)) return '--';
    return Number(v).toLocaleString('en-US', {
      minimumFractionDigits: decimals,
      maximumFractionDigits: decimals,
    }) + ' BTC';
  }

  function fmtCompactUSD(v) {
    if (v === null || v === undefined || !Number.isFinite(v)) return '--';
    const abs = Math.abs(v);
    const sign = v < 0 ? '-' : '';
    if (abs >= 1e9) return sign + '$' + (abs / 1e9).toFixed(2) + 'B';
    if (abs >= 1e6) return sign + '$' + (abs / 1e6).toFixed(2) + 'M';
    if (abs >= 1e3) return sign + '$' + (abs / 1e3).toFixed(1) + 'K';
    return sign + '$' + abs.toFixed(0);
  }

  function fmtPriceAxis(p) {
    if (!Number.isFinite(p)) return '--';
    if (p >= 1000) return '$' + Math.round(p).toLocaleString('en-US');
    return '$' + Number(p).toFixed(0);
  }

  function renderScaffold() {
    sectionEl.innerHTML = `
      <div class="panel-header">
        <div class="panel-title-group">
          <h2>
            URPD 筹码分布 &amp; 历史迁移热力图
            <span class="urpd-method-badge">普通 URPD · 非实体调整版</span>
          </h2>
          <div class="panel-subtitle">
            实时成本截面（NewHedge <code>weight=raw</code>）与 2015 至今高密筹码迁移轨迹（CheckOnChain + 每日增量拼接）
          </div>
        </div>
        <div class="urpd-header-right">
          <span class="pill" id="urpdStatusPill"><span class="dot"></span><span>加载 URPD 数据中...</span></span>
        </div>
      </div>

      <div class="urpd-callout">
        <strong>口径与数据完整性声明：</strong>
        当前采用 <strong>普通 URPD（UTXO 级成本价直方图，非 Entity-Adjusted 实体调整版）</strong>，同一实体内部地址转移产生的新 UTXO 成本变动亦会计入。
        历史迁移热力图来源于 CheckOnChain 高密热力档位（仅输出单档位 <code>&ge; ~5,000 BTC</code> 的集中持仓区），矩阵中 <code>null</code> 格代表缺失或低于 5,000 BTC 阈值，<strong>前端严格保持透明，绝不用 0 填充伪造</strong>。
      </div>

      <div class="urpd-kpi-grid">
        <div class="urpd-kpi-card">
          <div class="urpd-kpi-label"><span>最新截面日期 / 参考价</span></div>
          <div class="urpd-kpi-val num" id="urpdKpiDate">--</div>
          <div class="urpd-kpi-sub num" id="urpdKpiPrice">参考收盘价: --</div>
        </div>
        <div class="urpd-kpi-card">
          <div class="urpd-kpi-label"><span>URPD 统计总供应量</span></div>
          <div class="urpd-kpi-val num" id="urpdKpiSupply">--</div>
          <div class="urpd-kpi-sub num" id="urpdKpiProfit">盈利筹码占比: --</div>
        </div>
        <div class="urpd-kpi-card">
          <div class="urpd-kpi-label"><span>当前最大筹码集中区</span></div>
          <div class="urpd-kpi-val num" id="urpdKpiPeakPrice">--</div>
          <div class="urpd-kpi-sub num" id="urpdKpiPeakSupply">单档筹码量: --</div>
        </div>
        <div class="urpd-kpi-card">
          <div class="urpd-kpi-label"><span>历史热力图覆盖跨度</span></div>
          <div class="urpd-kpi-val num" id="urpdKpiHistSpan">加载中...</div>
          <div class="urpd-kpi-sub num" id="urpdKpiHistMeta">2015-01-01 至今 · 610 个对数价档</div>
        </div>
      </div>

      <div class="urpd-subcards">
        <!-- Subcard 1: Current Cross-Section -->
        <div class="urpd-subcard">
          <div class="urpd-subcard-head">
            <div>
              <div class="urpd-subcard-title">
                <span>图表 G · 当前 URPD 成本筹码分布</span>
                <span class="urpd-subcard-meta num" id="urpdDistMeta">数据源: data/urpd_daily.json</span>
              </div>
            </div>
            <div class="urpd-toolbar">
              <select class="urpd-select" id="urpdDateSelect" aria-label="选择 URPD 日期"></select>
              <div class="seg" id="urpdDistRangeSeg">
                <button type="button" data-val="focus" class="active">聚焦现价</button>
                <button type="button" data-val="market">全市场 (&ge;$100)</button>
                <button type="button" data-val="all">全部含 $0</button>
              </div>
              <div class="seg" id="urpdDistScaleSeg">
                <button type="button" data-val="linear" class="active">线性轴</button>
                <button type="button" data-val="log">对数轴</button>
              </div>
            </div>
          </div>
          <div class="urpd-dist-wrap" id="urpdDistWrap">
            <div id="urpdDistChart"></div>
            <div class="urpd-overlay" id="urpdDistOverlay">正在加载最新 URPD 截面数据...</div>
          </div>
          <div class="urpd-footnote num">
            <span>柱色: <span style="color:#10b981;">■ 盈利筹码 (&le; 现价)</span> · <span style="color:#ef4444;">■ 套牢筹码 (&gt; 现价)</span> · <span style="color:#f59e0b;">┆ 当前 BTC 参考价</span></span>
            <span id="urpdDistFootnote">口径: NewHedge cohort=all &amp; weight=raw（log200）</span>
          </div>
        </div>

        <!-- Subcard 2: Historical Migration Heatmap -->
        <div class="urpd-subcard">
          <div class="urpd-subcard-head">
            <div>
              <div class="urpd-subcard-title">
                <span>图表 H · 历史 URPD 筹码迁移热力图</span>
                <span class="urpd-subcard-meta num" id="urpdHmMeta">数据源: data/urpd_history_backfill.json (~20.3 MB) + 每日增量</span>
              </div>
            </div>
            <div class="urpd-toolbar">
              <div class="seg" id="urpdHmRangeSeg">
                <button type="button" data-val="1Y">近 1 年</button>
                <button type="button" data-val="2Y">近 2 年</button>
                <button type="button" data-val="4Y">近 4 年</button>
                <button type="button" data-val="ALL" class="active">全部 (2015~)</button>
              </div>
              <button type="button" class="urpd-btn" id="urpdHmResetBtn">重置视图</button>
            </div>
          </div>

          <div class="urpd-line-toggles">
            <div class="urpd-toggle-group" id="urpdHmLinesGroup">
              <button type="button" class="urpd-toggle-btn" data-line="price">
                <span class="urpd-line-swatch" style="background:#f8fafc;"></span>
                <span>BTC Price</span>
              </button>
              <button type="button" class="urpd-toggle-btn" data-line="trueMean">
                <span class="urpd-line-swatch" style="background:#38bdf8;"></span>
                <span>True Mean Price</span>
              </button>
              <button type="button" class="urpd-toggle-btn" data-line="sth">
                <span class="urpd-line-swatch" style="background:#e879f9;"></span>
                <span>STH Cost Basis</span>
              </button>
            </div>
            <div class="urpd-colorbar-legend num">
              <span>5K</span>
              <span class="urpd-colorbar-bar" title="对数色阶：5,000 BTC ~ 500,000+ BTC"></span>
              <span>500K+ BTC</span>
              <span class="urpd-null-swatch"><span class="urpd-null-box"></span><span>null (&lt;5K/无数据)</span></span>
            </div>
          </div>

          <div class="urpd-hm-wrap" id="urpdHeatmapWrap">
            <canvas id="urpdHeatmapCanvas"></canvas>
            <div class="urpd-overlay" id="urpdHmOverlay">正在加载历史 URPD 迁移底图（首次约 20.3 MB，浏览器将自动缓存）...</div>
            <div class="urpd-tooltip" id="urpdHeatmapTooltip"></div>
          </div>

          <div class="urpd-footnote num">
            <span>交互: 滚轮缩放时间轴（右侧价格轴滚轮可缩放置价区间）· 拖拽平移 · 双击重置视图</span>
            <span id="urpdHmFootnote">热力格仅展示单档位 &ge; 5,000 BTC 筹码密集带；未达阈值或历史缺失位置保持透明（null）</span>
          </div>
        </div>
      </div>
    `;
  }

  renderScaffold();

  const statusPill = document.getElementById('urpdStatusPill');
  const distOverlay = document.getElementById('urpdDistOverlay');
  const distChartEl = document.getElementById('urpdDistChart');
  const dateSelect = document.getElementById('urpdDateSelect');
  const hmOverlay = document.getElementById('urpdHmOverlay');
  const hmWrap = document.getElementById('urpdHeatmapWrap');
  const hmCanvas = document.getElementById('urpdHeatmapCanvas');
  const hmTooltip = document.getElementById('urpdHeatmapTooltip');

  function updateStatusPill() {
    if (!statusPill) return;
    if (uState.daily && uState.history) {
      const latest = uState.daily.latest?.date || '--';
      const totalDays = uState.history.dates.length;
      statusPill.className = 'pill ok';
      statusPill.innerHTML = `<span class="dot"></span><span>截面 ${latest} · 热力图 ${totalDays.toLocaleString('en-US')} 日</span>`;
    } else if (uState.daily) {
      statusPill.className = 'pill';
      statusPill.innerHTML = `<span class="dot"></span><span>截面已就绪 · 历史底图加载中</span>`;
    }
  }

  function updateDailyKPIs() {
    const daily = uState.daily;
    if (!daily || !daily.snapshots) return;
    const dates = Object.keys(daily.snapshots).sort();
    if (!dates.length) return;
    const activeDate = uState.selectedDate && daily.snapshots[uState.selectedDate]
      ? uState.selectedDate
      : dates[dates.length - 1];
    const snap = daily.snapshots[activeDate];
    if (!snap) return;

    const close = Number.isFinite(snap.close) ? snap.close : null;
    const total = Number.isFinite(snap.total_supply) ? snap.total_supply : snap.sum_supply;
    const buckets = Array.isArray(snap.buckets) ? snap.buckets : [];

    let profitSupply = 0;
    let peakMarketBucket = null;
    let peakAllBucket = null;
    for (let i = 0; i < buckets.length; i++) {
      const [pf, sup] = buckets[i];
      if (!Number.isFinite(pf) || !Number.isFinite(sup)) continue;
      if (!peakAllBucket || sup > peakAllBucket[1]) peakAllBucket = [pf, sup];
      if (pf >= 100 && (!peakMarketBucket || sup > peakMarketBucket[1])) {
        peakMarketBucket = [pf, sup];
      }
      if (close !== null && pf <= close) {
        profitSupply += sup;
      }
    }
    const peak = peakMarketBucket || peakAllBucket;
    const profitPct = close !== null && total > 0 ? (profitSupply / total) * 100 : null;

    document.getElementById('urpdKpiDate').textContent = activeDate;
    document.getElementById('urpdKpiPrice').textContent =
      close !== null ? `参考收盘价: ${fmtUSD(close, 2)}` : '参考收盘价: --';

    document.getElementById('urpdKpiSupply').textContent =
      Number.isFinite(total) ? `${(total / 1e6).toFixed(3)}M BTC` : '--';
    document.getElementById('urpdKpiProfit').textContent =
      profitPct !== null
        ? `现价下方盈利筹码: ${profitPct.toFixed(1)}% (${snap.bucket_count || buckets.length} 档)`
        : `${snap.bucket_count || buckets.length} 档`;

    if (peak) {
      document.getElementById('urpdKpiPeakPrice').textContent = fmtUSD(peak[0], 0);
      document.getElementById('urpdKpiPeakSupply').textContent =
        `流通高密峰: ${fmtBTC(peak[1], 0)}${peakAllBucket && peakAllBucket[0] < 100 ? '（已过滤 $0 创世沉淀）' : ''}`;
    }
  }

  function populateDateSelect() {
    if (!dateSelect || !uState.daily || !uState.daily.snapshots) return;
    const dates = Object.keys(uState.daily.snapshots).sort().reverse();
    const prev = uState.selectedDate;
    dateSelect.innerHTML = '';
    for (const d of dates) {
      const opt = document.createElement('option');
      opt.value = d;
      opt.textContent = d;
      dateSelect.appendChild(opt);
    }
    uState.selectedDate = prev && uState.daily.snapshots[prev] ? prev : dates[0];
    dateSelect.value = uState.selectedDate;
  }

  function renderDistChart() {
    if (!uState.daily || !uState.daily.snapshots || typeof echarts === 'undefined') return;
    const snap = uState.daily.snapshots[uState.selectedDate];
    if (!snap || !Array.isArray(snap.buckets) || !snap.buckets.length) {
      distOverlay.textContent = '当前所选日期无有效 URPD 桶数据';
      distOverlay.classList.remove('hidden');
      return;
    }

    distOverlay.classList.add('hidden');
    if (!uState.distChart) {
      uState.distChart = echarts.init(distChartEl, null, { renderer: 'canvas' });
    }

    const close = Number.isFinite(snap.close) ? snap.close : null;
    const total = Number.isFinite(snap.total_supply) ? snap.total_supply : snap.sum_supply;
    const rawBuckets = snap.buckets;

    const filtered = [];
    for (let i = 0; i < rawBuckets.length; i++) {
      const [pf, sup, rc, upnl] = rawBuckets[i];
      if (!Number.isFinite(pf) || !Number.isFinite(sup)) continue;
      if (uState.distRange === 'focus') {
        if (close !== null) {
          if (pf < close * 0.4 || pf > close * 1.6) continue;
        } else if (pf < 100) {
          continue;
        }
      } else if (uState.distRange === 'market') {
        if (pf < 100) continue;
      }
      const nextPf = i + 1 < rawBuckets.length ? rawBuckets[i + 1][0] : null;
      filtered.push({ pf, nextPf, sup, rc, upnl });
    }

    if (!filtered.length) {
      distOverlay.textContent = '所选价格区间内无 URPD 数据';
      distOverlay.classList.remove('hidden');
      return;
    }

    const xLabels = filtered.map((b) =>
      b.pf >= 1000 ? '$' + Math.round(b.pf).toLocaleString('en-US') : '$' + b.pf.toFixed(2)
    );

    const isLog = uState.distScale === 'log';
    const barData = filtered.map((b) => {
      const isProfit = close === null || b.pf <= close;
      const val = isLog ? (b.sup > 0 ? b.sup : null) : b.sup;
      return {
        value: val,
        raw: b,
        itemStyle: {
          color: isProfit ? 'rgba(16, 185, 129, 0.85)' : 'rgba(239, 68, 68, 0.85)',
          borderRadius: [2, 2, 0, 0],
        },
      };
    });

    let spotIdx = -1;
    if (close !== null) {
      let bestDiff = Infinity;
      for (let i = 0; i < filtered.length; i++) {
        const diff = Math.abs(filtered[i].pf - close);
        if (diff < bestDiff) {
          bestDiff = diff;
          spotIdx = i;
        }
      }
    }

    const markLine = spotIdx >= 0
      ? {
          symbol: ['none', 'none'],
          silent: true,
          lineStyle: { color: '#f59e0b', width: 1.5, type: 'dashed' },
          label: {
            show: true,
            position: 'insideEndTop',
            formatter: `现价 ${fmtUSD(close, 0)}`,
            color: '#fbbf24',
            backgroundColor: 'rgba(15, 23, 42, 0.9)',
            borderColor: 'rgba(245, 158, 11, 0.45)',
            borderWidth: 1,
            borderRadius: 4,
            padding: [3, 6],
            fontSize: 11,
            fontFamily: 'ui-monospace, Menlo, monospace',
          },
          data: [{ xAxis: spotIdx }],
        }
      : undefined;

    const option = {
      animation: false,
      backgroundColor: '#070b14',
      grid: { left: 66, right: 20, top: 28, bottom: 62 },
      tooltip: {
        trigger: 'axis',
        axisPointer: { type: 'shadow', shadowStyle: { color: 'rgba(148, 163, 184, 0.08)' } },
        backgroundColor: 'rgba(15, 23, 42, 0.96)',
        borderColor: '#334155',
        borderWidth: 1,
        textStyle: { color: '#f1f5f9', fontSize: 12 },
        formatter: (params) => {
          const item = params && params[0];
          const b = item && item.data && item.data.raw;
          if (!b) return '';
          const rangeText = b.nextPf !== null
            ? `${fmtUSD(b.pf, b.pf < 10 ? 2 : 0)} ~ ${fmtUSD(b.nextPf, b.nextPf < 10 ? 2 : 0)}`
            : `&ge; ${fmtUSD(b.pf, 0)}`;
          const share = total > 0 ? ((b.sup / total) * 100).toFixed(2) + '%' : '--';
          const status = close === null
            ? '--'
            : (b.pf <= close ? '<span style="color:#10b981;">盈利筹码</span>' : '<span style="color:#ef4444;">套牢筹码</span>');
          return `
            <div style="font-weight:700;margin-bottom:4px;">成本区间 ${rangeText}</div>
            <div>档位状态: ${status}</div>
            <div>持有筹码: <b>${fmtBTC(b.sup, 2)}</b> (${share})</div>
            <div>Realized Cap: <b>${fmtCompactUSD(b.rc)}</b></div>
            <div>Unrealized PnL: <b>${fmtCompactUSD(b.upnl)}</b></div>
          `;
        },
      },
      dataZoom: [
        { type: 'inside', xAxisIndex: 0, filterMode: 'none' },
        {
          type: 'slider',
          xAxisIndex: 0,
          height: 18,
          bottom: 10,
          borderColor: '#1f2937',
          backgroundColor: '#090d16',
          fillerColor: 'rgba(56, 189, 248, 0.16)',
          handleStyle: { color: '#38bdf8' },
          textStyle: { color: '#94a3b8', fontSize: 10 },
        },
      ],
      xAxis: {
        type: 'category',
        data: xLabels,
        axisLine: { lineStyle: { color: '#334155' } },
        axisTick: { show: false },
        axisLabel: { color: '#94a3b8', fontSize: 11, interval: 'auto' },
      },
      yAxis: {
        type: isLog ? 'log' : 'value',
        logBase: 10,
        min: isLog ? 1 : 0,
        splitLine: { lineStyle: { color: 'rgba(51, 65, 85, 0.35)', type: 'dashed' } },
        axisLabel: {
          color: '#94a3b8',
          fontSize: 11,
          formatter: (val) => {
            if (val >= 1e6) return (val / 1e6).toFixed(1) + 'M';
            if (val >= 1e3) return (val / 1e3).toFixed(0) + 'K';
            return String(val);
          },
        },
      },
      series: [
        {
          name: 'URPD Supply',
          type: 'bar',
          data: barData,
          barMaxWidth: 16,
          large: true,
          markLine,
        },
      ],
    };

    uState.distChart.setOption(option, { notMerge: true });
    document.getElementById('urpdDistMeta').textContent =
      `截面 ${uState.selectedDate} · 展示 ${filtered.length}/${rawBuckets.length} 档`;
  }

  // Binary search closest log10 price index in ascending prices array
  function findClosestPriceIdx(logPrices, targetPrice) {
    if (!logPrices.length || targetPrice <= 0) return -1;
    const t = Math.log10(targetPrice);
    let lo = 0;
    let hi = logPrices.length - 1;
    while (lo < hi) {
      const mid = (lo + hi) >> 1;
      if (logPrices[mid] < t) lo = mid + 1;
      else hi = mid;
    }
    if (lo > 0 && Math.abs(logPrices[lo - 1] - t) < Math.abs(logPrices[lo] - t)) {
      return lo - 1;
    }
    return lo;
  }

  function stitchDailyIntoHistory() {
    const h = uState.history;
    const d = uState.daily;
    if (!h || !d || !d.snapshots) return;

    const existingSet = new Set(h.dates);
    const logPrices = h.prices.map((p) => Math.log10(p));
    const minValidPrice = h.prices[0] * 0.96;
    const sortedDailyDates = Object.keys(d.snapshots).sort();
    let appended = 0;

    for (const dateStr of sortedDailyDates) {
      if (existingSet.has(dateStr)) continue;
      if (dateStr <= h.dates[h.dates.length - 1]) continue;

      const snap = d.snapshots[dateStr];
      if (!snap || !Array.isArray(snap.buckets)) continue;

      const accum = new Float64Array(h.prices.length);
      for (let i = 0; i < snap.buckets.length; i++) {
        const [pf, sup] = snap.buckets[i];
        if (!Number.isFinite(pf) || !Number.isFinite(sup) || sup <= 0 || pf < minValidPrice) {
          continue;
        }
        const pi = findClosestPriceIdx(logPrices, pf);
        if (pi >= 0) accum[pi] += sup;
      }

      // Apply same CheckOnChain >= 5,000 BTC high-density threshold; leave < 5,000 as null (never 0)
      const row = new Array(h.prices.length);
      let rowTotal = 0;
      for (let pi = 0; pi < accum.length; pi++) {
        if (accum[pi] >= 5000) {
          const rounded = Math.round(accum[pi] * 10000) / 10000;
          row[pi] = rounded;
          rowTotal += rounded;
        } else {
          row[pi] = null;
        }
      }

      h.dates.push(dateStr);
      h.supply_btc.push(row);
      h.daily_total_supply_btc.push(Math.round(rowTotal * 10000) / 10000);
      h.btc_price.push(Number.isFinite(snap.close) ? snap.close : null);
      h.true_mean_price.push(null);
      h.sth_cost_basis.push(null);
      existingSet.add(dateStr);
      appended++;
    }

    uState.stitchedCount += appended;
    updateHistorySummary();
  }

  function updateHistorySummary() {
    const h = uState.history;
    if (!h || !h.dates || !h.dates.length) return;
    const start = h.dates[0];
    const end = h.dates[h.dates.length - 1];
    document.getElementById('urpdKpiHistSpan').textContent = `${start} ~ ${end}`;
    const incNote = uState.stitchedCount > 0 ? ` · 含每日增量 +${uState.stitchedCount} 日` : '';
    document.getElementById('urpdKpiHistMeta').textContent =
      `共 ${h.dates.length.toLocaleString('en-US')} 日 × ${h.prices.length} 档${incNote}`;
    document.getElementById('urpdHmMeta').textContent =
      `覆盖 ${start} ~ ${end}（${h.dates.length.toLocaleString('en-US')} 日${incNote}）`;
  }

  function applyHeatmapPreset(preset) {
    const h = uState.history;
    if (!h || !h.dates.length) return;
    uState.hmRange = preset;
    const totalDays = h.dates.length;
    let count = totalDays;
    if (preset === '1Y') count = 365;
    else if (preset === '2Y') count = 730;
    else if (preset === '4Y') count = 1460;

    uState.view.startDateIdx = Math.max(0, totalDays - count);
    uState.view.endDateIdx = totalDays - 1;
    uState.view.minPriceIdx = 0;
    uState.view.maxPriceIdx = h.prices.length - 1;
    uState.offscreenKey = '';
    drawHeatmap();
  }

  function renderHeatmapCellsToOffscreen(plotW, plotH) {
    const h = uState.history;
    const { startDateIdx, endDateIdx, minPriceIdx, maxPriceIdx } = uState.view;
    const key = `${plotW}x${plotH}:${startDateIdx}-${endDateIdx}:${minPriceIdx}-${maxPriceIdx}:${h.dates.length}`;
    if (uState.offscreenCanvas && uState.offscreenKey === key) {
      return uState.offscreenCanvas;
    }

    if (!uState.offscreenCanvas) {
      uState.offscreenCanvas = document.createElement('canvas');
    }
    const off = uState.offscreenCanvas;
    if (off.width !== plotW || off.height !== plotH) {
      off.width = plotW;
      off.height = plotH;
    }
    const octx = off.getContext('2d');
    const img = octx.createImageData(plotW, plotH);
    const data = img.data; // Zeroed RGBA => transparent (preserves dark canvas bg for null cells)
    const lut = uState.lut;
    const matrix = h.supply_btc;
    const dSpan = endDateIdx - startDateIdx + 1;
    const pSpan = maxPriceIdx - minPriceIdx + 1;
    const lutSpan = LOG500K - LOG5K;

    // Precompute pixel-column -> [d0, d1] and pixel-row -> [p0, p1]
    const dStarts = new Int32Array(plotW);
    const dEnds = new Int32Array(plotW);
    for (let px = 0; px < plotW; px++) {
      const d0 = startDateIdx + Math.floor((px * dSpan) / plotW);
      let d1 = startDateIdx + Math.floor(((px + 1) * dSpan) / plotW) - 1;
      if (d1 < d0) d1 = d0;
      if (d1 > endDateIdx) d1 = endDateIdx;
      dStarts[px] = d0;
      dEnds[px] = d1;
    }

    const pStarts = new Int32Array(plotH);
    const pEnds = new Int32Array(plotH);
    for (let py = 0; py < plotH; py++) {
      const pTop = maxPriceIdx - Math.floor((py * pSpan) / plotH);
      let pBot = maxPriceIdx - Math.floor(((py + 1) * pSpan) / plotH) + 1;
      if (pBot > pTop) pBot = pTop;
      if (pBot < minPriceIdx) pBot = minPriceIdx;
      pStarts[py] = pBot;
      pEnds[py] = pTop;
    }

    for (let py = 0; py < plotH; py++) {
      const p0 = pStarts[py];
      const p1 = pEnds[py];
      const pStep = p1 - p0 > 4 ? Math.ceil((p1 - p0 + 1) / 4) : 1;
      const rowOffset = py * plotW * 4;

      for (let px = 0; px < plotW; px++) {
        const d0 = dStarts[px];
        const d1 = dEnds[px];
        const dStep = d1 - d0 > 4 ? Math.ceil((d1 - d0 + 1) / 4) : 1;

        let maxVal = null;
        for (let di = d0; di <= d1; di += dStep) {
          const row = matrix[di];
          if (!row) continue;
          for (let pi = p0; pi <= p1; pi += pStep) {
            const val = row[pi];
            if (val !== null && val !== undefined && val > 0) {
              if (maxVal === null || val > maxVal) maxVal = val;
            }
          }
        }

        // Strict null preservation: leave alpha=0 (transparent) when maxVal is null
        if (maxVal === null) continue;

        let norm = (Math.log10(Math.max(maxVal, 5000)) - LOG5K) / lutSpan;
        if (norm < 0) norm = 0;
        else if (norm > 1) norm = 1;
        const ci = Math.round(norm * 255) * 3;
        const idx = rowOffset + px * 4;
        data[idx + 0] = lut[ci + 0];
        data[idx + 1] = lut[ci + 1];
        data[idx + 2] = lut[ci + 2];
        data[idx + 3] = 235;
      }
    }

    octx.putImageData(img, 0, 0);
    uState.offscreenKey = key;
    return off;
  }

  function drawOverlayLine(ctx, seriesArr, color, lineWidth, rect) {
    const h = uState.history;
    const { startDateIdx, endDateIdx, minPriceIdx, maxPriceIdx } = uState.view;
    const logMinP = Math.log10(h.prices[minPriceIdx]);
    const logMaxP = Math.log10(h.prices[maxPriceIdx]);
    const logSpanP = logMaxP - logMinP || 1;
    const dSpan = Math.max(1, endDateIdx - startDateIdx);

    ctx.save();
    ctx.beginPath();
    ctx.rect(rect.left, rect.top, rect.width, rect.height);
    ctx.clip();

    ctx.strokeStyle = color;
    ctx.lineWidth = lineWidth;
    ctx.beginPath();
    let penDown = false;

    for (let di = startDateIdx; di <= endDateIdx; di++) {
      const val = seriesArr[di];
      if (val === null || val === undefined || !Number.isFinite(val) || val <= 0) {
        penDown = false;
        continue;
      }
      const x = rect.left + ((di - startDateIdx) / dSpan) * rect.width;
      const normY = (Math.log10(val) - logMinP) / logSpanP;
      const y = rect.bottom - normY * rect.height;
      if (!penDown) {
        ctx.moveTo(x, y);
        penDown = true;
      } else {
        ctx.lineTo(x, y);
      }
    }
    ctx.stroke();
    ctx.restore();
  }

  function drawHeatmap() {
    const h = uState.history;
    if (!h || !h.dates.length || !hmCanvas || !hmWrap) return;

    const cssW = hmWrap.clientWidth;
    const cssH = hmWrap.clientHeight;
    if (cssW <= 0 || cssH <= 0) return;

    const dpr = Math.min(window.devicePixelRatio || 1, 2);
    const targetW = Math.round(cssW * dpr);
    const targetH = Math.round(cssH * dpr);
    if (hmCanvas.width !== targetW || hmCanvas.height !== targetH) {
      hmCanvas.width = targetW;
      hmCanvas.height = targetH;
    }

    const ctx = hmCanvas.getContext('2d');
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.fillStyle = '#070b14';
    ctx.fillRect(0, 0, cssW, cssH);

    const marginLeft = 14;
    const marginTop = 14;
    const marginRight = 72;
    const marginBottom = 28;
    const plotW = Math.max(40, Math.floor(cssW - marginLeft - marginRight));
    const plotH = Math.max(40, Math.floor(cssH - marginTop - marginBottom));

    const rect = {
      left: marginLeft,
      top: marginTop,
      right: marginLeft + plotW,
      bottom: marginTop + plotH,
      width: plotW,
      height: plotH,
    };
    uState.plotRect = rect;

    // 1. Heatmap Cells
    const off = renderHeatmapCellsToOffscreen(plotW, plotH);
    ctx.save();
    ctx.imageSmoothingEnabled = false;
    ctx.drawImage(off, rect.left, rect.top, rect.width, rect.height);
    ctx.restore();

    // 2. Grid lines + Y Price Axis (log spaced ticks)
    const { startDateIdx, endDateIdx, minPriceIdx, maxPriceIdx } = uState.view;
    const minP = h.prices[minPriceIdx];
    const maxP = h.prices[maxPriceIdx];
    const logMinP = Math.log10(minP);
    const logMaxP = Math.log10(maxP);
    const logSpanP = logMaxP - logMinP || 1;

    const candidateTicks = [100, 200, 500, 1000, 2000, 3500, 5000, 10000, 15000, 20000, 30000, 45000, 65000, 90000, 120000];
    ctx.font = '11px ui-monospace, SFMono-Regular, Menlo, monospace';
    ctx.textBaseline = 'middle';
    ctx.textAlign = 'left';

    let lastDrawnY = Infinity;
    for (const tickP of candidateTicks) {
      if (tickP < minP * 0.98 || tickP > maxP * 1.02) continue;
      const y = rect.bottom - ((Math.log10(tickP) - logMinP) / logSpanP) * rect.height;
      if (y < rect.top + 8 || y > rect.bottom - 8) continue;
      if (Math.abs(lastDrawnY - y) < 26) continue;
      lastDrawnY = y;

      ctx.strokeStyle = 'rgba(51, 65, 85, 0.28)';
      ctx.lineWidth = 1;
      ctx.beginPath();
      ctx.moveTo(rect.left, y);
      ctx.lineTo(rect.right, y);
      ctx.stroke();

      ctx.fillStyle = '#94a3b8';
      ctx.fillText(fmtPriceAxis(tickP), rect.right + 6, y);
    }

    // 3. X Date Axis ticks
    const dSpan = Math.max(1, endDateIdx - startDateIdx);
    const maxXTicks = Math.max(3, Math.floor(plotW / 95));
    const stepD = Math.max(1, Math.ceil(dSpan / maxXTicks));
    ctx.textBaseline = 'top';
    ctx.textAlign = 'center';
    for (let di = startDateIdx; di <= endDateIdx; di += stepD) {
      const x = rect.left + ((di - startDateIdx) / dSpan) * rect.width;
      if (x < rect.left + 26 || x > rect.right - 26) continue;
      ctx.strokeStyle = 'rgba(51, 65, 85, 0.25)';
      ctx.lineWidth = 1;
      ctx.beginPath();
      ctx.moveTo(x, rect.top);
      ctx.lineTo(x, rect.bottom);
      ctx.stroke();

      ctx.fillStyle = '#94a3b8';
      const label = dSpan > 550 ? h.dates[di].slice(0, 7) : h.dates[di].slice(2);
      ctx.fillText(label, x, rect.bottom + 7);
    }

    // Plot border
    ctx.strokeStyle = '#1f2937';
    ctx.lineWidth = 1;
    ctx.strokeRect(rect.left, rect.top, rect.width, rect.height);

    // 4. Reference lines (Price, True Mean Price, STH Cost Basis)
    if (uState.lines.trueMean) {
      drawOverlayLine(ctx, h.true_mean_price, '#38bdf8', 1.6, rect);
    }
    if (uState.lines.sth) {
      drawOverlayLine(ctx, h.sth_cost_basis, '#e879f9', 1.6, rect);
    }
    if (uState.lines.price) {
      drawOverlayLine(ctx, h.btc_price, '#f8fafc', 1.75, rect);
    }

    // 5. Hover Crosshair
    if (uState.hover.inside && uState.hover.di >= 0 && uState.hover.pi >= 0) {
      ctx.save();
      ctx.strokeStyle = 'rgba(248, 250, 252, 0.42)';
      ctx.setLineDash([4, 4]);
      ctx.lineWidth = 1;
      ctx.beginPath();
      ctx.moveTo(uState.hover.x, rect.top);
      ctx.lineTo(uState.hover.x, rect.bottom);
      ctx.moveTo(rect.left, uState.hover.y);
      ctx.lineTo(rect.right, uState.hover.y);
      ctx.stroke();
      ctx.restore();
    }
  }

  function updateHeatmapTooltip(clientX, clientY) {
    const h = uState.history;
    if (!h || !h.dates.length || !hmWrap || !hmTooltip) return;

    const box = hmWrap.getBoundingClientRect();
    const x = clientX - box.left;
    const y = clientY - box.top;
    const rect = uState.plotRect;

    if (x < rect.left || x > rect.right || y < rect.top || y > rect.bottom) {
      uState.hover.inside = false;
      hmTooltip.classList.remove('visible');
      drawHeatmap();
      return;
    }

    const { startDateIdx, endDateIdx, minPriceIdx, maxPriceIdx } = uState.view;
    const fx = (x - rect.left) / Math.max(1, rect.width);
    const fy = (rect.bottom - y) / Math.max(1, rect.height);

    const di = Math.min(endDateIdx, Math.max(startDateIdx, Math.round(startDateIdx + fx * (endDateIdx - startDateIdx))));
    const pi = Math.min(maxPriceIdx, Math.max(minPriceIdx, Math.round(minPriceIdx + fy * (maxPriceIdx - minPriceIdx))));

    uState.hover = { inside: true, x, y, di, pi };
    drawHeatmap();

    const dateStr = h.dates[di];
    const priceStr = fmtPriceAxis(h.prices[pi]);
    const cellVal = h.supply_btc[di] ? h.supply_btc[di][pi] : null;
    const isStitched = h.metadata && dateStr > h.metadata.end_date;

    const supplyText = (cellVal !== null && cellVal !== undefined)
      ? `<span style="color:#fbbf24;">${fmtBTC(cellVal, 1)}</span>`
      : `<span style="color:#64748b;">null (&lt;5K / 缺失)</span>`;

    const daySum = h.daily_total_supply_btc[di];
    const btcP = h.btc_price[di];
    const meanP = h.true_mean_price[di];
    const sthP = h.sth_cost_basis[di];

    hmTooltip.innerHTML = `
      <div class="urpd-tt-title">
        <span class="num">${dateStr}</span>
        ${isStitched ? '<span class="urpd-tt-tag">每日增量</span>' : ''}
      </div>
      <div class="urpd-tt-row"><span class="urpd-tt-k">成本价档位</span><span class="urpd-tt-v">${priceStr}</span></div>
      <div class="urpd-tt-row"><span class="urpd-tt-k">该档位筹码</span><span class="urpd-tt-v">${supplyText}</span></div>
      <div class="urpd-tt-row"><span class="urpd-tt-k">当日高密合计</span><span class="urpd-tt-v">${daySum !== null ? fmtBTC(daySum, 0) : '--'}</span></div>
      <div class="urpd-tt-row"><span class="urpd-tt-k" style="color:#f8fafc;">BTC Price</span><span class="urpd-tt-v">${btcP !== null ? fmtUSD(btcP, 0) : '--'}</span></div>
      <div class="urpd-tt-row"><span class="urpd-tt-k" style="color:#38bdf8;">True Mean Price</span><span class="urpd-tt-v">${meanP !== null ? fmtUSD(meanP, 0) : '--'}</span></div>
      <div class="urpd-tt-row"><span class="urpd-tt-k" style="color:#e879f9;">STH Cost Basis</span><span class="urpd-tt-v">${sthP !== null ? fmtUSD(sthP, 0) : '--'}</span></div>
    `;

    hmTooltip.classList.add('visible');
    const ttW = hmTooltip.offsetWidth || 240;
    const ttH = hmTooltip.offsetHeight || 160;
    let left = x + 14;
    let top = y - ttH / 2;
    if (left + ttW > box.width - 8) left = x - ttW - 14;
    if (top < 6) top = 6;
    if (top + ttH > box.height - 6) top = box.height - ttH - 6;
    hmTooltip.style.left = `${left}px`;
    hmTooltip.style.top = `${top}px`;
  }

  function bindEvents() {
    dateSelect?.addEventListener('change', (e) => {
      uState.selectedDate = e.target.value;
      updateDailyKPIs();
      renderDistChart();
    });

    document.getElementById('urpdDistRangeSeg')?.addEventListener('click', (e) => {
      const btn = e.target.closest('button[data-val]');
      if (!btn) return;
      document.querySelectorAll('#urpdDistRangeSeg button').forEach((b) => b.classList.remove('active'));
      btn.classList.add('active');
      uState.distRange = btn.dataset.val;
      renderDistChart();
    });

    document.getElementById('urpdDistScaleSeg')?.addEventListener('click', (e) => {
      const btn = e.target.closest('button[data-val]');
      if (!btn) return;
      document.querySelectorAll('#urpdDistScaleSeg button').forEach((b) => b.classList.remove('active'));
      btn.classList.add('active');
      uState.distScale = btn.dataset.val;
      renderDistChart();
    });

    document.getElementById('urpdHmRangeSeg')?.addEventListener('click', (e) => {
      const btn = e.target.closest('button[data-val]');
      if (!btn) return;
      document.querySelectorAll('#urpdHmRangeSeg button').forEach((b) => b.classList.remove('active'));
      btn.classList.add('active');
      applyHeatmapPreset(btn.dataset.val);
    });

    document.getElementById('urpdHmResetBtn')?.addEventListener('click', () => {
      applyHeatmapPreset(uState.hmRange);
    });

    document.getElementById('urpdHmLinesGroup')?.addEventListener('click', (e) => {
      const btn = e.target.closest('button[data-line]');
      if (!btn) return;
      const key = btn.dataset.line;
      if (!(key in uState.lines)) return;
      uState.lines[key] = !uState.lines[key];
      btn.classList.toggle('inactive', !uState.lines[key]);
      drawHeatmap();
    });

    hmCanvas?.addEventListener('mousemove', (e) => {
      if (uState.drag.active && uState.history) {
        const rect = uState.plotRect;
        const sv = uState.drag.startView;
        const dx = e.clientX - uState.drag.startX;
        const dy = e.clientY - uState.drag.startY;
        const dSpan = sv.endDateIdx - sv.startDateIdx;
        const pSpan = sv.maxPriceIdx - sv.minPriceIdx;
        const shiftD = Math.round((-dx / Math.max(1, rect.width)) * dSpan);
        const shiftP = Math.round((dy / Math.max(1, rect.height)) * pSpan);

        const maxD = uState.history.dates.length - 1;
        let ns = sv.startDateIdx + shiftD;
        let ne = sv.endDateIdx + shiftD;
        if (ns < 0) { ne -= ns; ns = 0; }
        if (ne > maxD) { ns -= (ne - maxD); ne = maxD; }
        ns = Math.max(0, ns);

        const maxP = uState.history.prices.length - 1;
        let ps = sv.minPriceIdx + shiftP;
        let pe = sv.maxPriceIdx + shiftP;
        if (ps < 0) { pe -= ps; ps = 0; }
        if (pe > maxP) { ps -= (pe - maxP); pe = maxP; }
        ps = Math.max(0, ps);

        uState.view.startDateIdx = ns;
        uState.view.endDateIdx = ne;
        uState.view.minPriceIdx = ps;
        uState.view.maxPriceIdx = pe;
        drawHeatmap();
        return;
      }
      updateHeatmapTooltip(e.clientX, e.clientY);
    });

    hmCanvas?.addEventListener('mousedown', (e) => {
      if (!uState.history) return;
      uState.drag.active = true;
      uState.drag.startX = e.clientX;
      uState.drag.startY = e.clientY;
      uState.drag.startView = { ...uState.view };
      hmCanvas.style.cursor = 'grabbing';
    });

    window.addEventListener('mouseup', () => {
      if (uState.drag.active) {
        uState.drag.active = false;
        if (hmCanvas) hmCanvas.style.cursor = 'crosshair';
      }
    });

    hmCanvas?.addEventListener('mouseleave', () => {
      uState.hover.inside = false;
      hmTooltip?.classList.remove('visible');
      drawHeatmap();
    });

    hmCanvas?.addEventListener('dblclick', () => {
      applyHeatmapPreset(uState.hmRange);
    });

    hmCanvas?.addEventListener('wheel', (e) => {
      const h = uState.history;
      if (!h || !h.dates.length) return;
      e.preventDefault();
      const box = hmWrap.getBoundingClientRect();
      const x = e.clientX - box.left;
      const y = e.clientY - box.top;
      const rect = uState.plotRect;
      const factor = e.deltaY > 0 ? 1.18 : 0.84;

      if (x >= rect.right) {
        // Right price axis wheel -> Y-axis price zoom
        const span = uState.view.maxPriceIdx - uState.view.minPriceIdx;
        const newSpan = Math.min(h.prices.length - 1, Math.max(25, Math.round(span * factor)));
        const fy = Math.min(1, Math.max(0, (rect.bottom - y) / Math.max(1, rect.height)));
        const anchor = uState.view.minPriceIdx + fy * span;
        let ps = Math.round(anchor - fy * newSpan);
        let pe = ps + newSpan;
        if (ps < 0) { ps = 0; pe = newSpan; }
        if (pe > h.prices.length - 1) { pe = h.prices.length - 1; ps = Math.max(0, pe - newSpan); }
        uState.view.minPriceIdx = ps;
        uState.view.maxPriceIdx = pe;
      } else {
        // Plot area wheel -> X-axis time zoom
        const span = uState.view.endDateIdx - uState.view.startDateIdx;
        const newSpan = Math.min(h.dates.length - 1, Math.max(30, Math.round(span * factor)));
        const fx = Math.min(1, Math.max(0, (x - rect.left) / Math.max(1, rect.width)));
        const anchor = uState.view.startDateIdx + fx * span;
        let ds = Math.round(anchor - fx * newSpan);
        let de = ds + newSpan;
        if (ds < 0) { ds = 0; de = newSpan; }
        if (de > h.dates.length - 1) { de = h.dates.length - 1; ds = Math.max(0, de - newSpan); }
        uState.view.startDateIdx = ds;
        uState.view.endDateIdx = de;
      }
      drawHeatmap();
    }, { passive: false });

    if (typeof ResizeObserver === 'function') {
      new ResizeObserver(() => {
        if (uState.distChart) uState.distChart.resize();
        drawHeatmap();
      }).observe(sectionEl);
    } else {
      window.addEventListener('resize', () => {
        if (uState.distChart) uState.distChart.resize();
        drawHeatmap();
      });
    }

    document.getElementById('refreshBtn')?.addEventListener('click', () => loadDailyURPD());
  }

  async function loadDailyURPD() {
    try {
      const resp = await fetch(`./data/urpd_daily.json?t=${Date.now()}`, { cache: 'no-store' });
      if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
      const payload = await resp.json();
      if (!payload || !payload.snapshots || !Object.keys(payload.snapshots).length) {
        throw new Error('data/urpd_daily.json 为空或格式异常');
      }
      uState.daily = payload;
      populateDateSelect();
      updateDailyKPIs();
      renderDistChart();
      stitchDailyIntoHistory();
      if (uState.history) drawHeatmap();
      updateStatusPill();
    } catch (err) {
      if (!uState.daily) {
        distOverlay.textContent = `加载当前 URPD 截面失败: ${err.message}`;
        distOverlay.classList.remove('hidden');
      }
      if (statusPill && !uState.history) {
        statusPill.className = 'pill warn';
        statusPill.innerHTML = `<span class="dot"></span><span>URPD 加载异常: ${err.message}</span>`;
      }
    }
  }

  async function loadHistoryURPD() {
    try {
      const resp = await fetch('./data/urpd_history_backfill.json');
      if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
      const payload = await resp.json();
      if (
        !payload ||
        !Array.isArray(payload.dates) ||
        !Array.isArray(payload.prices) ||
        !Array.isArray(payload.supply_btc) ||
        !payload.dates.length
      ) {
        throw new Error('data/urpd_history_backfill.json 结构无效');
      }
      uState.history = payload;
      stitchDailyIntoHistory();
      updateHistorySummary();
      hmOverlay?.classList.add('hidden');
      applyHeatmapPreset(uState.hmRange);
      updateStatusPill();
    } catch (err) {
      if (hmOverlay) {
        hmOverlay.textContent = `加载历史 URPD 热力图失败: ${err.message}`;
        hmOverlay.classList.remove('hidden');
      }
      if (statusPill && !uState.daily) {
        statusPill.className = 'pill warn';
        statusPill.innerHTML = `<span class="dot"></span><span>历史底图加载异常: ${err.message}</span>`;
      }
    }
  }

  bindEvents();
  loadDailyURPD();
  loadHistoryURPD();
})();
