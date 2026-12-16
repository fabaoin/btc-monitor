(() => {
  'use strict';

  const sectionEl = document.getElementById('urpdSection');
  if (!sectionEl) return;

  const LOG5K = Math.log10(5000);
  const LOG500K = Math.log10(500000);

  const uState = {
    daily: null,
    history: null,
    histPriceByIdx: [],
    histLogPrices: [],
    priceToHistIdx: new Map(),
    dateToHistIdx: new Map(),
    allDates: [],
    sliderPreset: 'YTD', // 'YTD' | '1Y' | '2Y' | 'ALL'
    sliderDates: [],
    selectedDate: null,
    userTouchedDate: false,
    baselineDate: null,
    userTouchedBaseline: false,
    trackedPrice: null,
    distRange: 'focus', // 'focus' | 'market' | 'all'
    distScale: 'linear', // 'linear' | 'log'
    lockYAxis: true,
    yAxisMaxCache: {},
    distChart: null,
    bandStep: 10000, // 10000 | 5000
    bandSupplyChart: null,
    bandDeltaChart: null,
    playTimer: null,
    sliderRafPending: false,
    hmRange: 'ALL', // '1Y' | '2Y' | '4Y' | 'ALL'
    stitchedCount: 0,
    lines: {
      price: true,
      trueMean: true,
      sth: true,
      realized: true,
    },
    realizedByDate: new Map(),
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

  function renderScaffold() {
    sectionEl.innerHTML = `
      <div class="panel-header">
        <div class="panel-title-group">
          <h2>
            URPD 筹码分布 &amp; 历史迁移热力图
            <span class="urpd-method-badge">普通 URPD · 非实体调整版</span>
          </h2>
          <div class="panel-subtitle">
            支持时间轴回放演变与单价位筹码量对比（NewHedge <code>weight=raw</code> 每日快照 + CheckOnChain 2015 至今历史底图）
          </div>
        </div>
        <div class="urpd-header-right">
          <span class="pill" id="urpdStatusPill"><span class="dot"></span><span>加载 URPD 数据中...</span></span>
        </div>
      </div>

      <div class="urpd-callout">
        <strong>口径与数据完整性声明：</strong>
        当前采用 <strong>普通 URPD（UTXO 级成本价直方图，非 Entity-Adjusted 实体调整版）</strong>，同一实体内部地址转移产生的新 UTXO 成本变动亦会计入。
        历史日度切片来源于 CheckOnChain 高密热力底图（仅保留单档位 <code>&ge; ~5,000 BTC</code> 的集中区），<code>null</code> 格代表缺失或低于 5,000 BTC 阈值，<strong>严格保持空缺不补零</strong>；每日新增全量快照来自 NewHedge (<code>weight=raw</code>)。
      </div>

      <div class="urpd-kpi-grid">
        <div class="urpd-kpi-card">
          <div class="urpd-kpi-label"><span>当前截面日期 / 参考价</span></div>
          <div class="urpd-kpi-val num" id="urpdKpiDate">--</div>
          <div class="urpd-kpi-sub num" id="urpdKpiPrice">参考收盘价: --</div>
        </div>
        <div class="urpd-kpi-card">
          <div class="urpd-kpi-label"><span id="urpdKpiSupplyLabel">URPD 统计总供应量</span></div>
          <div class="urpd-kpi-val num" id="urpdKpiSupply">--</div>
          <div class="urpd-kpi-sub num" id="urpdKpiProfit">盈利筹码占比: --</div>
        </div>
        <div class="urpd-kpi-card">
          <div class="urpd-kpi-label"><span>当期最大筹码集中区</span></div>
          <div class="urpd-kpi-val num" id="urpdKpiPeakPrice">--</div>
          <div class="urpd-kpi-sub num" id="urpdKpiPeakSupply">单档筹码量: --</div>
        </div>
        <div class="urpd-kpi-card">
          <div class="urpd-kpi-label"><span>全网平均成本 (Realized Price)</span></div>
          <div class="urpd-kpi-val num" id="urpdKpiRealized" style="color:#34d399;">--</div>
          <div class="urpd-kpi-sub num" id="urpdKpiRealizedSub">每日更新 · Explore21</div>
        </div>
        <div class="urpd-kpi-card">
          <div class="urpd-kpi-label"><span>历史热力图覆盖跨度</span></div>
          <div class="urpd-kpi-val num" id="urpdKpiHistSpan">加载中...</div>
          <div class="urpd-kpi-sub num" id="urpdKpiHistMeta">2015-01-01 至今 · 610 个对数价档</div>
        </div>
      </div>

      <div class="urpd-subcards">
        <!-- Subcard 1: Interactive Timeline Cross-Section + Single-Bar Tracker -->
        <div class="urpd-subcard">
          <div class="urpd-subcard-head">
            <div>
              <div class="urpd-subcard-title">
                <span>图表 G · URPD 成本筹码分布时间轴演变</span>
                <span class="urpd-subcard-meta num" id="urpdDistMeta">数据源: data/urpd_daily.json</span>
              </div>
            </div>
            <div class="urpd-toolbar">
              <select class="urpd-select" id="urpdDateSelect" aria-label="选择 URPD 日期"></select>
              <div class="seg" id="urpdDistRangeSeg">
                <button type="button" data-val="focus" class="active">固定聚焦窗</button>
                <button type="button" data-val="market">全市场 (&ge;$100)</button>
                <button type="button" data-val="all">全部含 $0</button>
              </div>
              <div class="seg" id="urpdDistScaleSeg">
                <button type="button" data-val="linear" class="active">线性轴</button>
                <button type="button" data-val="log">对数轴</button>
              </div>
              <button type="button" class="urpd-btn active" id="urpdLockYBtn" title="拖动日期时固定纵轴上限，便于直观比较筹码增减高度">锁定 Y 轴</button>
            </div>
          </div>

          <!-- Timeline Slider & Playback -->
          <div class="urpd-timeline-bar">
            <div class="urpd-timeline-top">
              <div class="seg" id="urpdSliderPresetSeg">
                <button type="button" data-val="YTD" class="active">今年以来</button>
                <button type="button" data-val="1Y">近 1 年</button>
                <button type="button" data-val="2Y">近 2 年</button>
                <button type="button" data-val="ALL">全部历史</button>
              </div>
              <div class="urpd-timeline-controls">
                <button type="button" class="urpd-btn" id="urpdStepPrevBtn" title="前一天">◀ 前一日</button>
                <button type="button" class="urpd-btn" id="urpdPlayBtn" title="自动按天播放筹码迁移">▶ 播放演变</button>
                <button type="button" class="urpd-btn" id="urpdStepNextBtn" title="后一天">后一日 ▶</button>
                <button type="button" class="urpd-btn" id="urpdLatestBtn" title="跳回最新日期">跳回最新</button>
              </div>
            </div>
            <div class="urpd-slider-row">
              <span class="urpd-slider-edge num" id="urpdSliderStartLbl">--</span>
              <input type="range" class="urpd-slider" id="urpdDateSlider" min="0" max="0" value="0" aria-label="URPD 日期时间轴滑块" />
              <span class="urpd-slider-edge num" id="urpdSliderEndLbl">--</span>
            </div>
            <div class="urpd-slider-status num">
              <span id="urpdSliderCurrentInfo">当前截面: --</span>
              <span id="urpdSliderSourceWrap"><span class="urpd-source-tag daily">每日全量快照</span></span>
            </div>
          </div>

          <!-- Single Price-Bar Tracker -->
          <div class="urpd-tracker-bar" id="urpdTrackerBar">
            <div class="urpd-tracker-head">
              <div class="urpd-tracker-title">
                <span>🎯 单价位柱子追踪对比</span>
                <span class="urpd-tracker-hint" id="urpdTrackerEmptyHint">点击下方柱状图中的任意一根价格柱，锁定追踪该成本价位随时间轴的筹码增量（Δ BTC）</span>
              </div>
              <div class="urpd-tracker-actions" id="urpdTrackerActions" style="display:none;">
                <label class="urpd-tracker-hint" for="urpdBaselineSelect">起始对比日:</label>
                <select class="urpd-select" id="urpdBaselineSelect" aria-label="选择追踪起始对比日期"></select>
                <button type="button" class="urpd-btn" id="urpdClearTrackBtn">清除追踪</button>
              </div>
            </div>
            <div class="urpd-tracker-grid" id="urpdTrackerGrid" style="display:none;">
              <div class="urpd-tracker-cell">
                <div class="urpd-tracker-k">锁定追踪价位</div>
                <div class="urpd-tracker-v num" id="urpdTrkPrice">--</div>
                <div class="urpd-tracker-sub num" id="urpdTrkPriceSub">--</div>
              </div>
              <div class="urpd-tracker-cell">
                <div class="urpd-tracker-k" id="urpdTrkBaseLbl">起始日筹码</div>
                <div class="urpd-tracker-v num" id="urpdTrkBaseVal">--</div>
                <div class="urpd-tracker-sub num" id="urpdTrkBaseSub">--</div>
              </div>
              <div class="urpd-tracker-cell">
                <div class="urpd-tracker-k" id="urpdTrkCurrLbl">当前滑块日筹码</div>
                <div class="urpd-tracker-v num" id="urpdTrkCurrVal">--</div>
                <div class="urpd-tracker-sub num" id="urpdTrkCurrSub">--</div>
              </div>
              <div class="urpd-tracker-cell">
                <div class="urpd-tracker-k">累计净变化 (Δ BTC)</div>
                <div class="urpd-tracker-v num" id="urpdTrkDeltaVal">--</div>
                <div class="urpd-tracker-sub num" id="urpdTrkDeltaSub">--</div>
              </div>
            </div>
          </div>

          <div class="urpd-dist-wrap" id="urpdDistWrap">
            <div id="urpdDistChart"></div>
            <div class="urpd-overlay" id="urpdDistOverlay">正在加载最新 URPD 截面数据...</div>
          </div>
          <div class="urpd-footnote num">
            <span>柱色: <span style="color:#10b981;">■ 盈利筹码 (&le; 当日参考价)</span> · <span style="color:#ef4444;">■ 套牢筹码 (&gt; 当日参考价)</span> · <span style="color:#38bdf8;">■ 点击任意柱锁定追踪</span> · <span style="color:#f59e0b;">┆ 参考价</span></span>
            <span id="urpdDistFootnote">口径: NewHedge 每日全量（log200）+ CheckOnChain 历史高密（&ge;5,000 BTC，未达阈值记 null）</span>
          </div>
        </div>

        <!-- Subcard 1B: Price-Band Aggregated Distribution & Net Change -->
        <div class="urpd-subcard" id="urpdBandCard">
          <div class="urpd-subcard-head">
            <div>
              <div class="urpd-subcard-title">
                <span>图表 G2 · 按价格区间聚合筹码分布与变化（高位减仓 / 低位承接一眼可见）</span>
                <span class="urpd-subcard-meta num" id="urpdBandMethodTag">同口径高密比较 (&ge;5,000 BTC)</span>
              </div>
            </div>
            <div class="urpd-toolbar">
              <label class="urpd-tracker-hint" for="urpdBandBaseSelect">对比起点:</label>
              <select class="urpd-select" id="urpdBandBaseSelect" aria-label="区间变化对比起始日期"></select>
              <div class="seg" id="urpdBandStepSeg">
                <button type="button" data-val="10000" class="active">$10k 分段</button>
                <button type="button" data-val="5000">$5k 分段</button>
              </div>
            </div>
          </div>

          <!-- Synchronized Timeline Slider & Playback for Chart G2 -->
          <div class="urpd-timeline-bar" id="urpdBandTimelineBar">
            <div class="urpd-timeline-top">
              <div class="seg" id="urpdBandSliderPresetSeg">
                <button type="button" data-val="YTD" class="active">今年以来</button>
                <button type="button" data-val="1Y">近 1 年</button>
                <button type="button" data-val="2Y">近 2 年</button>
                <button type="button" data-val="ALL">全部历史</button>
              </div>
              <div class="urpd-timeline-controls">
                <button type="button" class="urpd-btn" id="urpdBandStepPrevBtn" title="前一天">◀ 前一日</button>
                <button type="button" class="urpd-btn" id="urpdBandPlayBtn" title="自动按天播放筹码区间演变">▶ 播放演变</button>
                <button type="button" class="urpd-btn" id="urpdBandStepNextBtn" title="后一天">后一日 ▶</button>
                <button type="button" class="urpd-btn" id="urpdBandLatestBtn" title="跳回最新日期">跳回最新</button>
              </div>
            </div>
            <div class="urpd-slider-row">
              <span class="urpd-slider-edge num" id="urpdBandSliderStartLbl">--</span>
              <input type="range" class="urpd-slider" id="urpdBandDateSlider" min="0" max="0" value="0" aria-label="图表 G2 URPD 日期时间轴滑块" />
              <span class="urpd-slider-edge num" id="urpdBandSliderEndLbl">--</span>
            </div>
            <div class="urpd-slider-status num">
              <span id="urpdBandSliderCurrentInfo">当前截面: --</span>
              <span id="urpdBandSliderSourceWrap"><span class="urpd-source-tag daily">每日全量快照</span></span>
            </div>
          </div>

          <div class="urpd-band-summary num" id="urpdBandSummary">
            <div class="urpd-band-stat">
              <div class="urpd-band-stat-k">对比时间窗口</div>
              <div class="urpd-band-stat-v" id="urpdBandSpan">--</div>
            </div>
            <div class="urpd-band-stat">
              <div class="urpd-band-stat-k">最大净增区间 (筹码迁入)</div>
              <div class="urpd-band-stat-v pos" id="urpdBandTopGain">--</div>
            </div>
            <div class="urpd-band-stat">
              <div class="urpd-band-stat-k">最大净减区间 (筹码迁出)</div>
              <div class="urpd-band-stat-v neg" id="urpdBandTopLoss">--</div>
            </div>
          </div>

          <div class="urpd-band-grid">
            <div class="urpd-band-pane">
              <div class="urpd-band-pane-title">
                <span>各价格区间筹码量对比（起始日 vs 当前滑块日）</span>
                <span class="num" id="urpdBandSupplyHint">--</span>
              </div>
              <div class="urpd-band-chart-wrap" id="urpdBandSupplyWrap">
                <div id="urpdBandSupplyChart"></div>
              </div>
            </div>
            <div class="urpd-band-pane">
              <div class="urpd-band-pane-title">
                <span>区间净变化 Δ BTC（右绿 = 增加 · 左红 = 减少）</span>
                <span class="num" id="urpdBandDeltaHint">--</span>
              </div>
              <div class="urpd-band-chart-wrap" id="urpdBandDeltaWrap">
                <div id="urpdBandDeltaChart"></div>
              </div>
            </div>
          </div>

          <div class="urpd-footnote num">
            <span>统计口径: 仅对各区间内非 <code>null</code> 成本桶求和；若某区间无有效桶则记为 <code>null</code>（不补零）。图表 G2 与图表 G 时间轴双向同步，拖动任一滑块实时刷新。</span>
            <span>左图色标: <span style="color:#94a3b8;">■ 起始日</span> · <span style="color:#10b981;">■ 盈利区间</span> · <span style="color:#f59e0b;">■ 现价所在区间</span> · <span style="color:#ef4444;">■ 套牢区间</span></span>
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
                <span>BTC价格</span>
              </button>
              <button type="button" class="urpd-toggle-btn" data-line="trueMean">
                <span class="urpd-line-swatch" style="background:#38bdf8;"></span>
                <span>活跃筹码平均成本（True Mean，剔除长期沉睡币）</span>
              </button>
              <button type="button" class="urpd-toggle-btn" data-line="realized">
                <span class="urpd-line-swatch" style="background:#34d399;"></span>
                <span>全网平均成本 (Realized Price)</span>
              </button>
              <button type="button" class="urpd-toggle-btn" data-line="sth">
                <span class="urpd-line-swatch" style="background:#e879f9;"></span>
                <span>短期持有者平均成本（155天内买入）</span>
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
            <span>交互: 滚轮缩放时间轴（右侧价格轴滚轮可缩放价格区间）· 拖拽平移 · 双击重置视图</span>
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
  const dateSlider = document.getElementById('urpdDateSlider');
  const bandDateSlider = document.getElementById('urpdBandDateSlider');
  const baselineSelect = document.getElementById('urpdBaselineSelect');
  const bandBaseSelect = document.getElementById('urpdBandBaseSelect');
  const bandSupplyChartEl = document.getElementById('urpdBandSupplyChart');
  const bandDeltaChartEl = document.getElementById('urpdBandDeltaChart');
  const bandSupplyWrap = document.getElementById('urpdBandSupplyWrap');
  const bandDeltaWrap = document.getElementById('urpdBandDeltaWrap');
  const playBtn = document.getElementById('urpdPlayBtn');
  const bandPlayBtn = document.getElementById('urpdBandPlayBtn');
  const lockYBtn = document.getElementById('urpdLockYBtn');
  const hmOverlay = document.getElementById('urpdHmOverlay');
  const hmWrap = document.getElementById('urpdHeatmapWrap');
  const hmCanvas = document.getElementById('urpdHeatmapCanvas');
  const hmTooltip = document.getElementById('urpdHeatmapTooltip');

  function getLatestDailyClose() {
    if (!uState.daily || !uState.daily.snapshots) return null;
    const dates = Object.keys(uState.daily.snapshots).sort();
    if (!dates.length) return null;
    const snap = uState.daily.snapshots[dates[dates.length - 1]];
    return snap && Number.isFinite(snap.close) ? snap.close : null;
  }

  function buildUnifiedIndices() {
    const dateSet = new Set();
    uState.dateToHistIdx.clear();

    if (uState.history && Array.isArray(uState.history.dates)) {
      const h = uState.history;
      for (let i = 0; i < h.dates.length; i++) {
        const d = h.dates[i];
        uState.dateToHistIdx.set(d, i);
        dateSet.add(d);
      }
      uState.histPriceByIdx = h.prices.slice();
      uState.histLogPrices = h.prices.map((p) => Math.log10(p));
      uState.priceToHistIdx.clear();
      for (let pi = 0; pi < h.prices.length; pi++) {
        uState.priceToHistIdx.set(h.prices[pi], pi);
      }
    }

    if (uState.daily && uState.daily.snapshots) {
      for (const d of Object.keys(uState.daily.snapshots)) {
        dateSet.add(d);
      }
    }

    uState.allDates = Array.from(dateSet).sort();
    uState.yAxisMaxCache = {};
    applySliderPreset(uState.sliderPreset, { preserveSelected: true });
  }

  function applySliderPreset(preset, opts = {}) {
    uState.sliderPreset = preset;
    const all = uState.allDates;
    if (!all.length) {
      uState.sliderDates = [];
      return;
    }

    const latest = all[all.length - 1];
    const latestYear = latest.slice(0, 4);
    let filtered = all;

    if (preset === 'YTD') {
      const ytdStart = `${latestYear}-01-01`;
      const idx = all.findIndex((d) => d >= ytdStart);
      filtered = idx >= 0 ? all.slice(idx) : all;
    } else if (preset === '1Y') {
      filtered = all.slice(Math.max(0, all.length - 366));
    } else if (preset === '2Y') {
      filtered = all.slice(Math.max(0, all.length - 731));
    }

    uState.sliderDates = filtered;

    if (!opts.preserveSelected || !uState.userTouchedDate || !filtered.includes(uState.selectedDate)) {
      uState.selectedDate = filtered[filtered.length - 1];
    }
    if (!uState.userTouchedBaseline || !filtered.includes(uState.baselineDate)) {
      uState.baselineDate = filtered[0];
    }

    populateTimelineControls();
  }

  function populateTimelineControls() {
    const dates = uState.sliderDates;
    if (!dates.length) return;

    // Populate date dropdown (newest first for convenient jump)
    if (dateSelect) {
      dateSelect.innerHTML = '';
      for (let i = dates.length - 1; i >= 0; i--) {
        const opt = document.createElement('option');
        opt.value = dates[i];
        opt.textContent = dates[i];
        dateSelect.appendChild(opt);
      }
      dateSelect.value = uState.selectedDate;
    }

    // Populate baseline selectors (chronological)
    for (const sel of [baselineSelect, bandBaseSelect]) {
      if (!sel) continue;
      sel.innerHTML = '';
      for (let i = 0; i < dates.length; i++) {
        const opt = document.createElement('option');
        opt.value = dates[i];
        opt.textContent = dates[i];
        sel.appendChild(opt);
      }
      sel.value = uState.baselineDate;
    }

    const idx = dates.indexOf(uState.selectedDate);
    const sliderVal = String(idx >= 0 ? idx : dates.length - 1);
    const maxVal = String(Math.max(0, dates.length - 1));
    for (const sl of [dateSlider, bandDateSlider]) {
      if (!sl) continue;
      sl.min = '0';
      sl.max = maxVal;
      sl.value = sliderVal;
      sl.disabled = dates.length <= 1;
    }

    for (const id of ['urpdSliderStartLbl', 'urpdBandSliderStartLbl']) {
      const el = document.getElementById(id);
      if (el) el.textContent = dates[0];
    }
    for (const id of ['urpdSliderEndLbl', 'urpdBandSliderEndLbl']) {
      const el = document.getElementById(id);
      if (el) el.textContent = dates[dates.length - 1];
    }
    for (const segId of ['urpdSliderPresetSeg', 'urpdBandSliderPresetSeg']) {
      document.querySelectorAll(`#${segId} button[data-val]`).forEach((b) => {
        b.classList.toggle('active', b.dataset.val === uState.sliderPreset);
      });
    }
  }

  // Returns unified snapshot object for dateStr; strictly preserves null in history matrix
  function getCrossSectionForDate(dateStr) {
    if (!dateStr) return null;

    if (uState.daily && uState.daily.snapshots && uState.daily.snapshots[dateStr]) {
      const snap = uState.daily.snapshots[dateStr];
      return {
        date: dateStr,
        close: Number.isFinite(snap.close) ? snap.close : null,
        totalSupply: Number.isFinite(snap.total_supply) ? snap.total_supply : snap.sum_supply,
        sourceType: 'daily',
        bucketCount: snap.bucket_count || (snap.buckets ? snap.buckets.length : 0),
        buckets: snap.buckets || [],
      };
    }

    if (uState.history && uState.dateToHistIdx.has(dateStr)) {
      const di = uState.dateToHistIdx.get(dateStr);
      const h = uState.history;
      const row = h.supply_btc[di];
      const buckets = new Array(h.prices.length);
      for (let pi = 0; pi < h.prices.length; pi++) {
        buckets[pi] = [h.prices[pi], row[pi], null, null];
      }
      const closeVal = h.btc_price[di];
      const totalVal = h.daily_total_supply_btc[di];
      return {
        date: dateStr,
        close: Number.isFinite(closeVal) ? closeVal : null,
        totalSupply: Number.isFinite(totalVal) ? totalVal : null,
        sourceType: 'history',
        bucketCount: h.prices.length,
        buckets,
      };
    }

    return null;
  }

  // Strictly returns number | null (never converts null to 0)
  function lookupSupplyAtPrice(dateStr, targetPf) {
    if (!dateStr || !Number.isFinite(targetPf)) return { val: null, sourceType: 'missing', actualPrice: targetPf };

    if (uState.daily && uState.daily.snapshots && uState.daily.snapshots[dateStr]) {
      const buckets = uState.daily.snapshots[dateStr].buckets || [];
      let best = null;
      let bestRel = Infinity;
      for (let i = 0; i < buckets.length; i++) {
        const pf = buckets[i][0];
        if (!Number.isFinite(pf)) continue;
        if (pf === targetPf) {
          best = buckets[i];
          bestRel = 0;
          break;
        }
        const denom = Math.max(Math.abs(targetPf), 1);
        const rel = Math.abs(pf - targetPf) / denom;
        if (rel < bestRel) {
          bestRel = rel;
          best = buckets[i];
        }
      }
      if (best && bestRel <= 0.005) {
        return {
          val: Number.isFinite(best[1]) ? best[1] : null,
          sourceType: 'daily',
          actualPrice: best[0],
        };
      }
      return { val: null, sourceType: 'daily', actualPrice: targetPf };
    }

    if (uState.history && uState.dateToHistIdx.has(dateStr)) {
      const di = uState.dateToHistIdx.get(dateStr);
      let pi = uState.priceToHistIdx.get(targetPf);
      if (pi === undefined && uState.histLogPrices.length && targetPf >= uState.histPriceByIdx[0] * 0.99) {
        const cand = findClosestPriceIdx(uState.histLogPrices, targetPf);
        if (cand >= 0 && Math.abs(uState.histPriceByIdx[cand] - targetPf) / Math.max(targetPf, 1) <= 0.015) {
          pi = cand;
        }
      }
      if (pi !== undefined && uState.history.supply_btc[di]) {
        const raw = uState.history.supply_btc[di][pi];
        return {
          val: raw !== null && raw !== undefined && Number.isFinite(raw) ? raw : null,
          sourceType: 'history',
          actualPrice: uState.histPriceByIdx[pi],
        };
      }
    }

    return { val: null, sourceType: 'missing', actualPrice: targetPf };
  }

  function getPriceBounds() {
    if (uState.distRange === 'all') return { minP: 0, maxP: Infinity };
    if (uState.distRange === 'market') return { minP: 100, maxP: Infinity };
    const refClose = getLatestDailyClose() || 47400;
    let minP = Math.min(refClose * 0.35, 15000);
    let maxP = Math.max(refClose * 2.0, 125000);
    if (Number.isFinite(uState.trackedPrice) && uState.trackedPrice >= 100) {
      minP = Math.min(minP, uState.trackedPrice * 0.92);
      maxP = Math.max(maxP, uState.trackedPrice * 1.08);
    }
    return { minP, maxP };
  }

  function computeLockedYAxisMax() {
    const key = `${uState.sliderPreset}:${uState.distRange}:${uState.trackedPrice || 'none'}:${uState.allDates.length}`;
    if (uState.yAxisMaxCache[key]) return uState.yAxisMaxCache[key];

    const { minP, maxP } = getPriceBounds();
    let globalMax = 0;

    for (let i = 0; i < uState.sliderDates.length; i++) {
      const snap = getCrossSectionForDate(uState.sliderDates[i]);
      if (!snap || !snap.buckets) continue;
      for (let j = 0; j < snap.buckets.length; j++) {
        const [pf, sup] = snap.buckets[j];
        if (sup === null || sup === undefined || !Number.isFinite(pf) || !Number.isFinite(sup)) continue;
        if (pf < minP || pf > maxP) continue;
        if (sup > globalMax) globalMax = sup;
      }
    }

    if (globalMax <= 0) return undefined;
    // Nice ceiling step (e.g. 50K or 100K)
    const step = globalMax > 500000 ? 100000 : 50000;
    const niceMax = Math.ceil((globalMax * 1.05) / step) * step;
    uState.yAxisMaxCache[key] = niceMax;
    return niceMax;
  }

  function updateStatusPill() {
    if (!statusPill) return;
    if (uState.daily && uState.history) {
      const latest = uState.allDates[uState.allDates.length - 1] || '--';
      const totalDays = uState.history.dates.length;
      statusPill.className = 'pill ok';
      statusPill.innerHTML = `<span class="dot"></span><span>截面 ${uState.selectedDate || latest} · 历史 ${totalDays.toLocaleString('en-US')} 日</span>`;
    } else if (uState.daily) {
      statusPill.className = 'pill';
      statusPill.innerHTML = `<span class="dot"></span><span>每日截面已就绪 · 历史时间轴加载中</span>`;
    }
  }

  function updateDailyKPIs(cross) {
    if (!cross) return;
    const close = cross.close;
    const total = cross.totalSupply;
    const buckets = cross.buckets || [];

    let profitSupply = 0;
    let calcTotal = 0;
    let peakMarketBucket = null;
    let peakAllBucket = null;

    for (let i = 0; i < buckets.length; i++) {
      const [pf, sup] = buckets[i];
      if (!Number.isFinite(pf) || sup === null || sup === undefined || !Number.isFinite(sup)) continue;
      calcTotal += sup;
      if (!peakAllBucket || sup > peakAllBucket[1]) peakAllBucket = [pf, sup];
      if (pf >= 100 && (!peakMarketBucket || sup > peakMarketBucket[1])) {
        peakMarketBucket = [pf, sup];
      }
      if (close !== null && pf <= close) {
        profitSupply += sup;
      }
    }

    const peak = peakMarketBucket || peakAllBucket;
    const denom = Number.isFinite(total) && total > 0 ? total : calcTotal;
    const profitPct = close !== null && denom > 0 ? (profitSupply / denom) * 100 : null;

    document.getElementById('urpdKpiDate').textContent = cross.date;
    document.getElementById('urpdKpiPrice').textContent =
      close !== null ? `参考收盘价: ${fmtUSD(close, 2)}` : '参考收盘价: --';

    document.getElementById('urpdKpiSupplyLabel').textContent =
      cross.sourceType === 'history' ? '高密档位合计 (≥5K)' : 'URPD 统计总供应量';
    document.getElementById('urpdKpiSupply').textContent =
      Number.isFinite(denom) && denom > 0 ? `${(denom / 1e6).toFixed(3)}M BTC` : '--';
    document.getElementById('urpdKpiProfit').textContent =
      profitPct !== null
        ? `参考价下方盈利占比: ${profitPct.toFixed(1)}% (${cross.sourceType === 'history' ? '仅高密档位' : `${cross.bucketCount} 档`})`
        : `${cross.bucketCount} 档`;

    if (peak) {
      document.getElementById('urpdKpiPeakPrice').textContent = fmtUSD(peak[0], 0);
      document.getElementById('urpdKpiPeakSupply').textContent =
        `流通高密峰: ${fmtBTC(peak[1], 0)}${peakAllBucket && peakAllBucket[0] < 100 ? '（已过滤 $0 创世）' : ''}`;
    } else {
      document.getElementById('urpdKpiPeakPrice').textContent = '--';
      document.getElementById('urpdKpiPeakSupply').textContent = '单档筹码量: --';
    }
  }

  function updateSliderStatusBar(cross) {
    if (!cross) return;
    const idx = uState.sliderDates.indexOf(cross.date);
    const total = uState.sliderDates.length;
    const infoText = `当前截面: ${cross.date}（第 ${idx + 1}/${total} 日 · 参考价 ${cross.close !== null ? fmtUSD(cross.close, 0) : '--'}）`;
    const srcHtml = cross.sourceType === 'daily'
      ? '<span class="urpd-source-tag daily">NewHedge 每日全量快照 (1,035 档)</span>'
      : '<span class="urpd-source-tag history">CheckOnChain 历史切片 (&ge;5,000 BTC 档位 · 未达阈值记 null)</span>';

    for (const id of ['urpdSliderCurrentInfo', 'urpdBandSliderCurrentInfo']) {
      const el = document.getElementById(id);
      if (el) el.textContent = infoText;
    }
    for (const id of ['urpdSliderSourceWrap', 'urpdBandSliderSourceWrap']) {
      const el = document.getElementById(id);
      if (el) el.innerHTML = srcHtml;
    }
    if (dateSelect && dateSelect.value !== cross.date) {
      dateSelect.value = cross.date;
    }
    if (idx >= 0) {
      const valStr = String(idx);
      for (const sl of [dateSlider, bandDateSlider]) {
        if (sl && sl.value !== valStr) sl.value = valStr;
      }
    }
  }

  function updateTrackerBar() {
    const emptyHint = document.getElementById('urpdTrackerEmptyHint');
    const actionsEl = document.getElementById('urpdTrackerActions');
    const gridEl = document.getElementById('urpdTrackerGrid');

    if (!Number.isFinite(uState.trackedPrice)) {
      if (emptyHint) emptyHint.style.display = 'inline';
      if (actionsEl) actionsEl.style.display = 'none';
      if (gridEl) gridEl.style.display = 'none';
      return;
    }

    if (emptyHint) emptyHint.style.display = 'none';
    if (actionsEl) actionsEl.style.display = 'flex';
    if (gridEl) gridEl.style.display = 'grid';

    const targetPf = uState.trackedPrice;
    const baseDate = uState.baselineDate || uState.sliderDates[0];
    const currDate = uState.selectedDate;

    const baseRes = lookupSupplyAtPrice(baseDate, targetPf);
    const currRes = lookupSupplyAtPrice(currDate, targetPf);

    document.getElementById('urpdTrkPrice').textContent =
      targetPf >= 100 ? fmtUSD(targetPf, 0) : fmtUSD(targetPf, 2);
    document.getElementById('urpdTrkPriceSub').textContent =
      targetPf < 100 ? '创世低价档（历史底图仅覆盖 ≥$101.16）' : '已锁定成本价档 · 图表 G/H 同步高亮';

    document.getElementById('urpdTrkBaseLbl').textContent = `起始日 (${baseDate || '--'})`;
    const baseValEl = document.getElementById('urpdTrkBaseVal');
    const baseSubEl = document.getElementById('urpdTrkBaseSub');
    if (baseRes.val !== null) {
      baseValEl.className = 'urpd-tracker-v num';
      baseValEl.textContent = fmtBTC(baseRes.val, 0);
      baseSubEl.textContent = baseRes.sourceType === 'daily' ? '全量快照数值' : '高密档位数值 (≥5K)';
    } else {
      baseValEl.className = 'urpd-tracker-v num muted';
      baseValEl.textContent = 'null（<5K / 缺失）';
      baseSubEl.textContent = baseRes.sourceType === 'history' ? '低于 5,000 BTC 门槛，未补零' : '该档位无数据';
    }

    document.getElementById('urpdTrkCurrLbl').textContent = `当前日 (${currDate || '--'})`;
    const currValEl = document.getElementById('urpdTrkCurrVal');
    const currSubEl = document.getElementById('urpdTrkCurrSub');
    if (currRes.val !== null) {
      currValEl.className = 'urpd-tracker-v num';
      currValEl.textContent = fmtBTC(currRes.val, 0);
      currSubEl.textContent = currRes.sourceType === 'daily' ? '全量快照数值' : '高密档位数值 (≥5K)';
    } else {
      currValEl.className = 'urpd-tracker-v num muted';
      currValEl.textContent = 'null（<5K / 缺失）';
      currSubEl.textContent = currRes.sourceType === 'history' ? '低于 5,000 BTC 门槛，未补零' : '该档位无数据';
    }

    const deltaValEl = document.getElementById('urpdTrkDeltaVal');
    const deltaSubEl = document.getElementById('urpdTrkDeltaSub');
    if (baseRes.val !== null && currRes.val !== null) {
      const diff = currRes.val - baseRes.val;
      const pct = baseRes.val > 0 ? (diff / baseRes.val) * 100 : null;
      const sign = diff > 0 ? '+' : '';
      deltaValEl.className = `urpd-tracker-v num ${diff > 0 ? 'pos' : (diff < 0 ? 'neg' : '')}`;
      deltaValEl.textContent = `${sign}${fmtBTC(diff, 0)}`;
      deltaSubEl.textContent = pct !== null
        ? `相对变化 ${diff > 0 ? '+' : ''}${pct.toFixed(1)}% (${baseDate} → ${currDate})`
        : `${baseDate} → ${currDate}`;
    } else {
      deltaValEl.className = 'urpd-tracker-v num muted';
      deltaValEl.textContent = '含 null 无法直减';
      deltaSubEl.textContent = '按数据完整性规则，缺失/低于5K格不按 0 计算';
    }
  }

  function renderDistChart() {
    if (typeof echarts === 'undefined') return;
    const cross = getCrossSectionForDate(uState.selectedDate);
    if (!cross || !Array.isArray(cross.buckets) || !cross.buckets.length) {
      distOverlay.textContent = '当前所选日期无有效 URPD 桶数据';
      distOverlay.classList.remove('hidden');
      return;
    }

    updateDailyKPIs(cross);
    updateSliderStatusBar(cross);
    updateTrackerBar();

    distOverlay.classList.add('hidden');
    if (!uState.distChart) {
      uState.distChart = echarts.init(distChartEl, null, { renderer: 'canvas' });
      uState.distChart.getZr().on('click', (event) => {
        const pt = [event.offsetX, event.offsetY];
        if (!uState.distChart.containPixel('grid', pt)) return;
        const coord = uState.distChart.convertFromPixel({ seriesIndex: 0 }, pt);
        if (!coord || !Number.isFinite(coord[0])) return;
        const xIdx = Math.round(coord[0]);
        const opt = uState.distChart.getOption();
        const sData = opt && opt.series && opt.series[0] && opt.series[0].data;
        const item = sData && sData[xIdx];
        const b = item && item.raw;
        if (!b || !Number.isFinite(b.pf)) return;
        uState.trackedPrice = uState.trackedPrice === b.pf ? null : b.pf;
        renderDistChart();
        if (uState.history) drawHeatmap();
      });
    }

    const close = cross.close;
    const total = cross.totalSupply;
    const rawBuckets = cross.buckets;
    const { minP, maxP } = getPriceBounds();

    const filtered = [];
    for (let i = 0; i < rawBuckets.length; i++) {
      const [pf, sup, rc, upnl] = rawBuckets[i];
      if (!Number.isFinite(pf)) continue;
      if (pf < minP || pf > maxP) continue;
      const nextPf = i + 1 < rawBuckets.length ? rawBuckets[i + 1][0] : null;
      filtered.push({
        pf,
        nextPf,
        sup: sup !== null && sup !== undefined && Number.isFinite(sup) ? sup : null,
        rc,
        upnl,
      });
    }

    if (!filtered.length) {
      distOverlay.textContent = '所选价格区间内无 URPD 档位';
      distOverlay.classList.remove('hidden');
      return;
    }

    const xLabels = filtered.map((b) =>
      b.pf >= 1000 ? '$' + Math.round(b.pf).toLocaleString('en-US') : '$' + b.pf.toFixed(2)
    );

    const isLog = uState.distScale === 'log';
    let trackedIdx = -1;
    let spotIdx = -1;
    let bestSpotDiff = Infinity;

    const barData = filtered.map((b, idx) => {
      const isTracked = Number.isFinite(uState.trackedPrice) && Math.abs(b.pf - uState.trackedPrice) / Math.max(uState.trackedPrice, 1) < 0.005;
      if (isTracked) trackedIdx = idx;

      if (close !== null) {
        const diff = Math.abs(b.pf - close);
        if (diff < bestSpotDiff) {
          bestSpotDiff = diff;
          spotIdx = idx;
        }
      }

      const isProfit = close === null || b.pf <= close;
      const val = b.sup === null ? null : (isLog ? (b.sup > 0 ? b.sup : null) : b.sup);
      return {
        value: val,
        raw: b,
        itemStyle: isTracked
          ? {
              color: '#38bdf8',
              borderColor: '#f8fafc',
              borderWidth: 2,
              borderRadius: [3, 3, 0, 0],
            }
          : {
              color: isProfit ? 'rgba(16, 185, 129, 0.85)' : 'rgba(239, 68, 68, 0.85)',
              borderRadius: [2, 2, 0, 0],
            },
      };
    });

    const markLineData = [];
    if (spotIdx >= 0) {
      markLineData.push({
        xAxis: spotIdx,
        lineStyle: { color: '#f59e0b', width: 1.5, type: 'dashed' },
        label: {
          show: true,
          position: 'insideEndTop',
          formatter: `参考价 ${fmtUSD(close, 0)}`,
          color: '#fbbf24',
          backgroundColor: 'rgba(15, 23, 42, 0.92)',
          borderColor: 'rgba(245, 158, 11, 0.5)',
          borderWidth: 1,
          borderRadius: 4,
          padding: [3, 6],
          fontSize: 11,
          fontFamily: 'ui-monospace, Menlo, monospace',
        },
      });
    }
    if (trackedIdx >= 0) {
      markLineData.push({
        xAxis: trackedIdx,
        lineStyle: { color: '#38bdf8', width: 1.5, type: 'dotted' },
        label: {
          show: true,
          position: 'insideStartTop',
          distance: 18,
          formatter: `追踪 ${fmtUSD(filtered[trackedIdx].pf, 0)}`,
          color: '#7dd3fc',
          backgroundColor: 'rgba(15, 23, 42, 0.92)',
          borderColor: 'rgba(56, 189, 248, 0.55)',
          borderWidth: 1,
          borderRadius: 4,
          padding: [3, 6],
          fontSize: 11,
          fontFamily: 'ui-monospace, Menlo, monospace',
        },
      });
    }

    const lockedMax = !isLog && uState.lockYAxis ? computeLockedYAxisMax() : undefined;
    const nonNullCount = filtered.filter((b) => b.sup !== null).length;

    const option = {
      animation: false,
      backgroundColor: '#070b14',
      grid: { left: 66, right: 20, top: 30, bottom: 62 },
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
          const share = total > 0 && b.sup !== null ? ((b.sup / total) * 100).toFixed(2) + '%' : '--';
          const status = close === null
            ? '--'
            : (b.pf <= close ? '<span style="color:#10b981;">盈利筹码</span>' : '<span style="color:#ef4444;">套牢筹码</span>');
          const supplyStr = b.sup !== null
            ? `<b>${fmtBTC(b.sup, 2)}</b> (${share})`
            : '<span style="color:#94a3b8;">null（&lt; 5,000 BTC / 未填充）</span>';
          const extra = cross.sourceType === 'daily'
            ? `<div>Realized Cap: <b>${fmtCompactUSD(b.rc)}</b></div><div>Unrealized PnL: <b>${fmtCompactUSD(b.upnl)}</b></div>`
            : `<div style="color:#7dd3fc;margin-top:2px;">点击该价位柱即可锁定追踪演变</div>`;
          return `
            <div style="font-weight:700;margin-bottom:4px;">成本区间 ${rangeText} (${cross.date})</div>
            <div>档位状态: ${status}</div>
            <div>持有筹码: ${supplyStr}</div>
            ${extra}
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
        max: lockedMax,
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
          large: false, // Keep false so every price bar supports direct click-to-track
          markLine: markLineData.length
            ? { symbol: ['none', 'none'], silent: true, data: markLineData }
            : undefined,
        },
      ],
    };

    uState.distChart.setOption(option, { notMerge: true });
    document.getElementById('urpdDistMeta').textContent =
      `截面 ${cross.date} · 有效柱 ${nonNullCount}/${filtered.length} 档` +
      (cross.sourceType === 'history' ? '（历史高密 ≥5K）' : '（每日全量）');

    renderBandCharts();
  }

  function buildPriceBands(step) {
    const bands = [{ label: '<$20k', lo: 0, hi: 20000 }];
    for (let lo = 20000; lo < 100000; lo += step) {
      const hi = lo + step;
      bands.push({
        label: `$${Math.round(lo / 1000)}k–$${Math.round(hi / 1000)}k`,
        lo,
        hi,
      });
    }
    bands.push({ label: '>$100k', lo: 100000, hi: Infinity });
    return bands;
  }

  function formatAxisBTCShort(val) {
    const abs = Math.abs(val);
    const sign = val < 0 ? '-' : '';
    if (abs >= 1e6) return sign + (abs / 1e6).toFixed(1) + 'M';
    if (abs >= 1e3) return sign + Math.round(abs / 1e3) + 'K';
    return sign + Math.round(abs);
  }

  function computeBandComparison(baseDate, currDate, step) {
    const bands = buildPriceBands(step);
    const bothDaily = Boolean(
      uState.daily &&
      uState.daily.snapshots &&
      uState.daily.snapshots[baseDate] &&
      uState.daily.snapshots[currDate]
    );

    const h = uState.history;
    const useHistoryGrid = !bothDaily && h && uState.dateToHistIdx.has(baseDate) && uState.dateToHistIdx.has(currDate);
    let baseBuckets = null;
    let currBuckets = null;
    let currClose = null;
    let modeLabel = '';

    if (bothDaily) {
      baseBuckets = uState.daily.snapshots[baseDate].buckets || [];
      currBuckets = uState.daily.snapshots[currDate].buckets || [];
      currClose = uState.daily.snapshots[currDate].close;
      modeLabel = '同口径对比: NewHedge 每日全量';
    } else if (useHistoryGrid) {
      const bi = uState.dateToHistIdx.get(baseDate);
      const ci = uState.dateToHistIdx.get(currDate);
      baseBuckets = h.prices.map((p, pi) => [p, h.supply_btc[bi][pi]]);
      currBuckets = h.prices.map((p, pi) => [p, h.supply_btc[ci][pi]]);
      currClose = h.btc_price[ci];
      modeLabel = '同口径对比: ≥5,000 BTC 高密档位（含 ≥$101.16）';
    } else {
      const bSnap = getCrossSectionForDate(baseDate);
      const cSnap = getCrossSectionForDate(currDate);
      baseBuckets = bSnap ? bSnap.buckets : [];
      currBuckets = cSnap ? cSnap.buckets : [];
      currClose = cSnap ? cSnap.close : null;
      modeLabel = cSnap && cSnap.sourceType === 'daily' ? 'NewHedge 每日全量' : '≥5,000 BTC 高密档位';
    }

    const aggregateIntoBands = (buckets) => {
      const sums = new Array(bands.length).fill(0);
      const counts = new Array(bands.length).fill(0);
      for (let i = 0; i < buckets.length; i++) {
        const pf = buckets[i][0];
        const sup = buckets[i][1];
        if (!Number.isFinite(pf) || sup === null || sup === undefined || !Number.isFinite(sup)) continue;
        let bi = 0;
        if (pf >= 100000) {
          bi = bands.length - 1;
        } else if (pf >= 20000) {
          bi = 1 + Math.floor((pf - 20000) / step);
          if (bi >= bands.length - 1) bi = bands.length - 2;
        }
        sums[bi] += sup;
        counts[bi] += 1;
      }
      return bands.map((b, idx) => ({
        total: counts[idx] > 0 ? sums[idx] : null,
        count: counts[idx],
      }));
    };

    const baseAgg = aggregateIntoBands(baseBuckets || []);
    const currAgg = aggregateIntoBands(currBuckets || []);

    const rows = bands.map((b, idx) => {
      const baseVal = baseAgg[idx].total;
      const currVal = currAgg[idx].total;
      const delta = baseVal !== null && currVal !== null ? currVal - baseVal : null;
      return {
        label: b.label,
        lo: b.lo,
        hi: b.hi,
        baseVal,
        baseCount: baseAgg[idx].count,
        currVal,
        currCount: currAgg[idx].count,
        delta,
      };
    });

    return { rows, currClose, modeLabel, baseDate, currDate };
  }

  function renderBandCharts() {
    if (typeof echarts === 'undefined' || !bandSupplyChartEl || !bandDeltaChartEl) return;
    const currDate = uState.selectedDate;
    const baseDate = uState.baselineDate || (uState.sliderDates.length ? uState.sliderDates[0] : currDate);
    if (!currDate || !baseDate) return;

    const isTall = uState.bandStep === 5000;
    bandSupplyWrap?.classList.toggle('tall', isTall);
    bandDeltaWrap?.classList.toggle('tall', isTall);

    if (!uState.bandSupplyChart) {
      uState.bandSupplyChart = echarts.init(bandSupplyChartEl, null, { renderer: 'canvas' });
    } else {
      uState.bandSupplyChart.resize();
    }
    if (!uState.bandDeltaChart) {
      uState.bandDeltaChart = echarts.init(bandDeltaChartEl, null, { renderer: 'canvas' });
    } else {
      uState.bandDeltaChart.resize();
    }

    const res = computeBandComparison(baseDate, currDate, uState.bandStep);
    const { rows, currClose, modeLabel } = res;

    document.getElementById('urpdBandMethodTag').textContent = modeLabel;
    document.getElementById('urpdBandSpan').textContent = `${baseDate} → ${currDate}`;
    document.getElementById('urpdBandSupplyHint').textContent =
      currClose !== null ? `当前参考价 ${fmtUSD(currClose, 0)}` : '--';

    let topGain = null;
    let topLoss = null;
    for (const r of rows) {
      if (r.delta === null) continue;
      if (r.delta > 0 && (!topGain || r.delta > topGain.delta)) topGain = r;
      if (r.delta < 0 && (!topLoss || r.delta < topLoss.delta)) topLoss = r;
    }

    document.getElementById('urpdBandTopGain').textContent = topGain
      ? `${topGain.label} (+${fmtBTC(topGain.delta, 0)})`
      : '无明显净增';
    document.getElementById('urpdBandTopLoss').textContent = topLoss
      ? `${topLoss.label} (${fmtBTC(topLoss.delta, 0)})`
      : '无明显净减';
    document.getElementById('urpdBandDeltaHint').textContent =
      topLoss && topGain ? `${topLoss.label} ↓ · ${topGain.label} ↑` : `${baseDate} → ${currDate}`;

    const yCats = rows.map((r) => r.label);

    const formatTooltipRow = (idx) => {
      const r = rows[idx];
      if (!r) return '';
      const baseStr = r.baseVal !== null ? `${fmtBTC(r.baseVal, 0)} (${r.baseCount}档)` : 'null（未达阈值/缺失）';
      const currStr = r.currVal !== null ? `${fmtBTC(r.currVal, 0)} (${r.currCount}档)` : 'null（未达阈值/缺失）';
      let deltaStr = '<span style="color:#94a3b8;">含 null 无法直减</span>';
      if (r.delta !== null) {
        const sign = r.delta > 0 ? '+' : '';
        const color = r.delta >= 0 ? '#10b981' : '#ef4444';
        const pct = r.baseVal > 0 ? ` (${sign}${((r.delta / r.baseVal) * 100).toFixed(1)}%)` : '';
        deltaStr = `<b style="color:${color};">${sign}${fmtBTC(r.delta, 0)}${pct}</b>`;
      }
      return `
        <div style="font-weight:700;margin-bottom:4px;">价格区间 ${r.label}</div>
        <div>起始日 (${baseDate}): <b>${baseStr}</b></div>
        <div>当前日 (${currDate}): <b>${currStr}</b></div>
        <div>净变化 Δ BTC: ${deltaStr}</div>
      `;
    };

    const supplyOption = {
      animation: false,
      backgroundColor: '#070b14',
      grid: { left: 82, right: 20, top: 26, bottom: 26 },
      legend: {
        top: 0,
        right: 8,
        itemWidth: 12,
        itemHeight: 8,
        textStyle: { color: '#94a3b8', fontSize: 11 },
        data: ['起始日', '当前日'],
      },
      tooltip: {
        trigger: 'axis',
        axisPointer: { type: 'shadow', shadowStyle: { color: 'rgba(148, 163, 184, 0.08)' } },
        backgroundColor: 'rgba(15, 23, 42, 0.96)',
        borderColor: '#334155',
        borderWidth: 1,
        textStyle: { color: '#f1f5f9', fontSize: 12 },
        formatter: (params) => (params && params.length ? formatTooltipRow(params[0].dataIndex) : ''),
      },
      xAxis: {
        type: 'value',
        splitLine: { lineStyle: { color: 'rgba(51, 65, 85, 0.3)', type: 'dashed' } },
        axisLabel: { color: '#94a3b8', fontSize: 11, formatter: formatAxisBTCShort },
      },
      yAxis: {
        type: 'category',
        data: yCats,
        axisLine: { lineStyle: { color: '#334155' } },
        axisTick: { show: false },
        axisLabel: { color: '#cbd5e1', fontSize: 11, fontFamily: 'ui-monospace, Menlo, monospace' },
      },
      series: [
        {
          name: '起始日',
          type: 'bar',
          barGap: '15%',
          barMaxWidth: 12,
          itemStyle: { color: 'rgba(148, 163, 184, 0.42)', borderRadius: [0, 2, 2, 0] },
          data: rows.map((r) => r.baseVal),
        },
        {
          name: '当前日',
          type: 'bar',
          barMaxWidth: 12,
          data: rows.map((r) => {
            let col = 'rgba(16, 185, 129, 0.88)';
            if (currClose !== null) {
              if (currClose >= r.lo && currClose < r.hi) col = 'rgba(245, 158, 11, 0.92)';
              else if (r.lo >= currClose) col = 'rgba(239, 68, 68, 0.88)';
            }
            return {
              value: r.currVal,
              itemStyle: { color: col, borderRadius: [0, 2, 2, 0] },
            };
          }),
        },
      ],
    };

    const deltaVals = rows.map((r) => r.delta).filter((v) => v !== null);
    const rawMinDelta = deltaVals.length ? Math.min(0, ...deltaVals) : 0;
    const rawMaxDelta = deltaVals.length ? Math.max(0, ...deltaVals) : 0;
    const padMinDelta = rawMinDelta < 0 ? rawMinDelta * 1.26 : 0;
    const padMaxDelta = rawMaxDelta > 0 ? rawMaxDelta * 1.26 : 0;

    const deltaOption = {
      animation: false,
      backgroundColor: '#070b14',
      grid: { left: 84, right: 20, top: 26, bottom: 26 },
      tooltip: {
        trigger: 'axis',
        axisPointer: { type: 'shadow', shadowStyle: { color: 'rgba(148, 163, 184, 0.08)' } },
        backgroundColor: 'rgba(15, 23, 42, 0.96)',
        borderColor: '#334155',
        borderWidth: 1,
        textStyle: { color: '#f1f5f9', fontSize: 12 },
        formatter: (params) => (params && params.length ? formatTooltipRow(params[0].dataIndex) : ''),
      },
      xAxis: {
        type: 'value',
        min: padMinDelta,
        max: padMaxDelta,
        splitLine: { lineStyle: { color: 'rgba(51, 65, 85, 0.3)', type: 'dashed' } },
        axisLabel: { color: '#94a3b8', fontSize: 11, formatter: formatAxisBTCShort },
      },
      yAxis: {
        type: 'category',
        data: yCats,
        axisLine: { lineStyle: { color: '#334155' } },
        axisTick: { show: false },
        axisLabel: { color: '#cbd5e1', fontSize: 11, fontFamily: 'ui-monospace, Menlo, monospace' },
      },
      series: [
        {
          name: 'Δ BTC',
          type: 'bar',
          barMaxWidth: 16,
          markLine: {
            symbol: ['none', 'none'],
            silent: true,
            lineStyle: { color: '#64748b', width: 1.2 },
            label: { show: false },
            data: [{ xAxis: 0 }],
          },
          data: rows.map((r) => {
            if (r.delta === null) return null;
            const isPos = r.delta >= 0;
            return {
              value: r.delta,
              itemStyle: {
                color: isPos ? 'rgba(16, 185, 129, 0.88)' : 'rgba(239, 68, 68, 0.88)',
                borderRadius: isPos ? [0, 3, 3, 0] : [3, 0, 0, 3],
              },
              label: {
                show: true,
                position: isPos ? 'right' : 'left',
                color: isPos ? '#34d399' : '#f87171',
                fontSize: 10.5,
                fontFamily: 'ui-monospace, Menlo, monospace',
                formatter: (p) => (p.value > 0 ? '+' : '') + formatAxisBTCShort(p.value),
              },
            };
          }),
        },
      ],
    };

    uState.bandSupplyChart.setOption(supplyOption, { notMerge: true });
    uState.bandDeltaChart.setOption(deltaOption, { notMerge: true });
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
    const data = img.data;
    const lut = uState.lut;
    const matrix = h.supply_btc;
    const dSpan = endDateIdx - startDateIdx + 1;
    const pSpan = maxPriceIdx - minPriceIdx + 1;
    const lutSpan = LOG500K - LOG5K;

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

    const off = renderHeatmapCellsToOffscreen(plotW, plotH);
    ctx.save();
    ctx.imageSmoothingEnabled = false;
    ctx.drawImage(off, rect.left, rect.top, rect.width, rect.height);
    ctx.restore();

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

    ctx.strokeStyle = '#1f2937';
    ctx.lineWidth = 1;
    ctx.strokeRect(rect.left, rect.top, rect.width, rect.height);

    if (uState.lines.trueMean) {
      drawOverlayLine(ctx, h.true_mean_price, '#38bdf8', 1.6, rect);
    }
    if (uState.lines.sth) {
      drawOverlayLine(ctx, h.sth_cost_basis, '#e879f9', 1.6, rect);
    }
    if (uState.lines.realized && uState.realizedByDate.size) {
      drawOverlayLine(ctx, h.dates.map(d => uState.realizedByDate.get(d) ?? null), '#34d399', 1.6, rect);
    }
    if (uState.lines.price) {
      drawOverlayLine(ctx, h.btc_price, '#f8fafc', 1.75, rect);
    }

    // Tracked price horizontal reference line on heatmap
    if (Number.isFinite(uState.trackedPrice) && uState.trackedPrice >= minP && uState.trackedPrice <= maxP) {
      const ty = rect.bottom - ((Math.log10(uState.trackedPrice) - logMinP) / logSpanP) * rect.height;
      ctx.save();
      ctx.strokeStyle = 'rgba(56, 189, 248, 0.8)';
      ctx.setLineDash([6, 4]);
      ctx.lineWidth = 1.25;
      ctx.beginPath();
      ctx.moveTo(rect.left, ty);
      ctx.lineTo(rect.right, ty);
      ctx.stroke();
      ctx.restore();
    }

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
    const realizedP = uState.realizedByDate.get(dateStr) ?? null;

    hmTooltip.innerHTML = `
      <div class="urpd-tt-title">
        <span class="num">${dateStr}</span>
        ${isStitched ? '<span class="urpd-tt-tag">每日增量</span>' : ''}
      </div>
      <div class="urpd-tt-row"><span class="urpd-tt-k">你指着的成本价位</span><span class="urpd-tt-v">${priceStr}</span></div>
      <div class="urpd-tt-row"><span class="urpd-tt-k">成本在这个价位的币</span><span class="urpd-tt-v">${supplyText}</span></div>
      <div class="urpd-tt-row"><span class="urpd-tt-k">当天密集价位里的币合计</span><span class="urpd-tt-v">${daySum !== null ? fmtBTC(daySum, 0) : '--'}</span></div>
      <div class="urpd-tt-row"><span class="urpd-tt-k" style="color:#f8fafc;">当天BTC价格</span><span class="urpd-tt-v">${btcP !== null ? fmtUSD(btcP, 0) : '--'}</span></div>
      <div class="urpd-tt-row"><span class="urpd-tt-k" style="color:#38bdf8;">活跃筹码平均成本</span><span class="urpd-tt-v">${meanP !== null ? fmtUSD(meanP, 0) : '--'}</span></div>
      <div class="urpd-tt-row"><span class="urpd-tt-k" style="color:#34d399;">全网平均成本</span><span class="urpd-tt-v">${realizedP !== null ? fmtUSD(realizedP, 0) : '--'}</span></div>
      <div class="urpd-tt-row"><span class="urpd-tt-k" style="color:#e879f9;">短期持有者平均成本</span><span class="urpd-tt-v">${sthP !== null ? fmtUSD(sthP, 0) : '--'}</span></div>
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

  function stopPlayback() {
    if (uState.playTimer) {
      clearInterval(uState.playTimer);
      uState.playTimer = null;
    }
    for (const btn of [playBtn, bandPlayBtn]) {
      if (!btn) continue;
      btn.textContent = '▶ 播放演变';
      btn.classList.remove('playing');
    }
  }

  function startPlayback() {
    if (uState.playTimer) {
      stopPlayback();
      return;
    }
    if (!uState.sliderDates.length) return;
    let idx = uState.sliderDates.indexOf(uState.selectedDate);
    if (idx < 0 || idx >= uState.sliderDates.length - 1) {
      idx = 0;
      uState.selectedDate = uState.sliderDates[0];
      uState.userTouchedDate = true;
      renderDistChart();
    }
    for (const btn of [playBtn, bandPlayBtn]) {
      if (!btn) continue;
      btn.textContent = '⏸ 暂停';
      btn.classList.add('playing');
    }
    uState.playTimer = setInterval(() => {
      const curIdx = uState.sliderDates.indexOf(uState.selectedDate);
      if (curIdx >= uState.sliderDates.length - 1) {
        stopPlayback();
        return;
      }
      uState.userTouchedDate = true;
      uState.selectedDate = uState.sliderDates[curIdx + 1];
      renderDistChart();
    }, 100);
  }

  function bindEvents() {
    dateSelect?.addEventListener('change', (e) => {
      stopPlayback();
      uState.userTouchedDate = true;
      uState.selectedDate = e.target.value;
      renderDistChart();
    });

    const onSliderInput = (e) => {
      stopPlayback();
      const idx = Number(e.target.value);
      if (!Number.isFinite(idx) || !uState.sliderDates[idx]) return;
      const valStr = String(idx);
      for (const sl of [dateSlider, bandDateSlider]) {
        if (sl && sl !== e.target && sl.value !== valStr) sl.value = valStr;
      }
      uState.userTouchedDate = true;
      uState.selectedDate = uState.sliderDates[idx];
      if (!uState.sliderRafPending) {
        uState.sliderRafPending = true;
        requestAnimationFrame(() => {
          uState.sliderRafPending = false;
          renderDistChart();
        });
      }
    };
    dateSlider?.addEventListener('input', onSliderInput);
    bandDateSlider?.addEventListener('input', onSliderInput);

    const onPresetClick = (e) => {
      const btn = e.target.closest('button[data-val]');
      if (!btn) return;
      stopPlayback();
      uState.userTouchedBaseline = false;
      applySliderPreset(btn.dataset.val, { preserveSelected: true });
      renderDistChart();
    };
    document.getElementById('urpdSliderPresetSeg')?.addEventListener('click', onPresetClick);
    document.getElementById('urpdBandSliderPresetSeg')?.addEventListener('click', onPresetClick);

    const onStepPrev = () => {
      stopPlayback();
      const idx = uState.sliderDates.indexOf(uState.selectedDate);
      if (idx > 0) {
        uState.userTouchedDate = true;
        uState.selectedDate = uState.sliderDates[idx - 1];
        renderDistChart();
      }
    };
    document.getElementById('urpdStepPrevBtn')?.addEventListener('click', onStepPrev);
    document.getElementById('urpdBandStepPrevBtn')?.addEventListener('click', onStepPrev);

    const onStepNext = () => {
      stopPlayback();
      const idx = uState.sliderDates.indexOf(uState.selectedDate);
      if (idx >= 0 && idx < uState.sliderDates.length - 1) {
        uState.userTouchedDate = true;
        uState.selectedDate = uState.sliderDates[idx + 1];
        renderDistChart();
      }
    };
    document.getElementById('urpdStepNextBtn')?.addEventListener('click', onStepNext);
    document.getElementById('urpdBandStepNextBtn')?.addEventListener('click', onStepNext);

    const onJumpLatest = () => {
      stopPlayback();
      if (!uState.sliderDates.length) return;
      uState.userTouchedDate = false;
      uState.selectedDate = uState.sliderDates[uState.sliderDates.length - 1];
      renderDistChart();
    };
    document.getElementById('urpdLatestBtn')?.addEventListener('click', onJumpLatest);
    document.getElementById('urpdBandLatestBtn')?.addEventListener('click', onJumpLatest);

    playBtn?.addEventListener('click', startPlayback);
    bandPlayBtn?.addEventListener('click', startPlayback);

    lockYBtn?.addEventListener('click', () => {
      uState.lockYAxis = !uState.lockYAxis;
      lockYBtn.classList.toggle('active', uState.lockYAxis);
      renderDistChart();
    });

    baselineSelect?.addEventListener('change', (e) => {
      uState.userTouchedBaseline = true;
      uState.baselineDate = e.target.value;
      if (bandBaseSelect && bandBaseSelect.value !== uState.baselineDate) {
        bandBaseSelect.value = uState.baselineDate;
      }
      updateTrackerBar();
      renderBandCharts();
    });

    bandBaseSelect?.addEventListener('change', (e) => {
      uState.userTouchedBaseline = true;
      uState.baselineDate = e.target.value;
      if (baselineSelect && baselineSelect.value !== uState.baselineDate) {
        baselineSelect.value = uState.baselineDate;
      }
      updateTrackerBar();
      renderBandCharts();
    });

    document.getElementById('urpdBandStepSeg')?.addEventListener('click', (e) => {
      const btn = e.target.closest('button[data-val]');
      if (!btn) return;
      document.querySelectorAll('#urpdBandStepSeg button').forEach((b) => b.classList.remove('active'));
      btn.classList.add('active');
      uState.bandStep = Number(btn.dataset.val) || 10000;
      renderBandCharts();
    });

    document.getElementById('urpdClearTrackBtn')?.addEventListener('click', () => {
      uState.trackedPrice = null;
      renderDistChart();
      if (uState.history) drawHeatmap();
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
        if (uState.bandSupplyChart) uState.bandSupplyChart.resize();
        if (uState.bandDeltaChart) uState.bandDeltaChart.resize();
        drawHeatmap();
      }).observe(sectionEl);
    } else {
      window.addEventListener('resize', () => {
        if (uState.distChart) uState.distChart.resize();
        if (uState.bandSupplyChart) uState.bandSupplyChart.resize();
        if (uState.bandDeltaChart) uState.bandDeltaChart.resize();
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
      stitchDailyIntoHistory();
      buildUnifiedIndices();
      renderDistChart();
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
      buildUnifiedIndices();
      updateHistorySummary();
      renderDistChart();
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

  async function loadRealizedPrice() {
    try {
      const resp = await fetch(`./data/supply_in_loss.json?t=${Date.now()}`, { cache: 'no-store' });
      if (!resp.ok) return;
      const j = await resp.json();
      (j.realized_price_series || []).forEach(([d, v]) => uState.realizedByDate.set(d, v));
      const cur = j.current || {};
      const el = document.getElementById('urpdKpiRealized');
      const sub = document.getElementById('urpdKpiRealizedSub');
      if (el && cur.realized_price) {
        el.textContent = fmtUSD(cur.realized_price, 0);
        const diff = (cur.close / cur.realized_price - 1) * 100;
        if (sub) sub.textContent = `${cur.date} · 现价较平均成本 ${diff >= 0 ? '+' : ''}${diff.toFixed(1)}%`;
      }
      if (uState.history) drawHeatmap();
    } catch (e) { /* optional overlay */ }
  }

  bindEvents();
  loadDailyURPD();
  loadHistoryURPD();
  loadRealizedPrice();
})();
