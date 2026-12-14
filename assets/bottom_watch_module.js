(() => {
  'use strict';

  const sectionEl = document.getElementById('bottomWatchSection');
  if (!sectionEl) return;

  const DEFAULT_TRANCHES = [
    { id: 't1', name: '试探仓（仅估值触发）', rule: '仅 MVRV Z-Score < 0', pct: 15, kind: 'mvrv' },
    { id: 't2', name: '第一批（双指标共振）', rule: '核心信号 >= 2/3 绿灯', pct: 30, kind: 'g2' },
    { id: 't3', name: '第二批（三指标共振）', rule: '核心信号 == 3/3 全共振', pct: 35, kind: 'g3' },
    { id: 't4', name: '机动仓（极端流动性）', rule: '预留长尾黑天鹅接针', pct: 20, kind: 'reserve' },
  ];

  const bwState = {
    data: null,
    mvrvOverride: null, // pure local override for scenario simulation
    capitalUsd: 10000,
    pcts: DEFAULT_TRANCHES.map((t) => t.pct),
  };

  function escapeHtml(str) {
    return String(str ?? '')
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;')
      .replace(/'/g, '&#39;');
  }

  function isNum(v) {
    return v !== null && v !== undefined && Number.isFinite(Number(v));
  }

  function fmtUSD(v, decimals = 0) {
    if (!isNum(v)) return '--';
    return '$' + Number(v).toLocaleString('en-US', {
      minimumFractionDigits: decimals,
      maximumFractionDigits: decimals,
    });
  }

  function fmtCompactUsd(v) {
    if (!isNum(v)) return '--';
    const num = Number(v);
    const sign = num < 0 ? '-' : '';
    const a = Math.abs(num);
    if (a >= 1e9) return `${sign}$${(a / 1e9).toFixed(2)}B`;
    if (a >= 1e6) return `${sign}$${(a / 1e6).toFixed(2)}M`;
    if (a >= 1e3) return `${sign}$${(a / 1e3).toFixed(1)}K`;
    return `${sign}$${a.toFixed(0)}`;
  }

  function fmtUtcToBjt(isoStr) {
    if (!isoStr) return '--';
    const d = new Date(isoStr);
    if (Number.isNaN(d.getTime())) return isoStr;
    const bjt = new Date(d.getTime() + 8 * 3600 * 1000);
    const y = bjt.getUTCFullYear();
    const m = String(bjt.getUTCMonth() + 1).padStart(2, '0');
    const day = String(bjt.getUTCDate()).padStart(2, '0');
    const hh = String(bjt.getUTCHours()).padStart(2, '0');
    const mm = String(bjt.getUTCMinutes()).padStart(2, '0');
    return `${y}-${m}-${day} ${hh}:${mm} UTC+8`;
  }

  function evalMvrvLocal(val) {
    if (!isNum(val)) {
      return { light: 'unknown', label: '数据缺失' };
    }
    const v = Number(val);
    if (v < 0) return { light: 'green', label: '已触发 (深度低估区 < 0)' };
    if (v <= 0.30) return { light: 'yellow', label: '接近低估区 (0 ~ 0.30)' };
    return { light: 'gray', label: '常规估值区 (> 0.30)' };
  }

  function lightText(light) {
    if (light === 'green') return '绿灯 · 已触发';
    if (light === 'yellow') return '黄灯 · 观察/酝酿';
    if (light === 'unknown') return '数据缺失';
    return '灰灯 · 未触发';
  }

  function renderDivergenceSummary(divObj, periodLabel) {
    if (!divObj) return `${periodLabel}: 数据缺失`;
    if (divObj.detected) {
      return `${periodLabel}确认底背离: ${divObj.pivot1_date} ($${Number(divObj.pivot1_low).toLocaleString('en-US')}, RSI ${divObj.pivot1_rsi}) → ${divObj.pivot2_date} ($${Number(divObj.pivot2_low).toLocaleString('en-US')}, RSI ${divObj.pivot2_rsi})`;
    }
    if (divObj.forming) {
      return `${periodLabel}酝酿背离: ${divObj.pivot1_date} (RSI ${divObj.pivot1_rsi}) → ${divObj.pivot2_date} (RSI ${divObj.pivot2_rsi})`;
    }
    return `${periodLabel}: 未触发低位底背离结构`;
  }

  function getComputedResonance() {
    const sigs = bwState.data?.signals || {};
    const mvrvRaw = sigs.mvrv_zscore || {};
    const baseMvrv = isNum(mvrvRaw.effective_value)
      ? mvrvRaw.effective_value
      : bwState.data?.mvrv_z_score;
    const effMvrv = bwState.mvrvOverride !== null ? bwState.mvrvOverride : baseMvrv;
    const mvrvEval = bwState.mvrvOverride !== null
      ? evalMvrvLocal(effMvrv)
      : (mvrvRaw.light ? { light: mvrvRaw.light, label: mvrvRaw.label || '数据缺失' } : evalMvrvLocal(baseMvrv));

    const wkSig = sigs.capitulation_weekly || { light: 'unknown', label: '数据缺失' };
    const rsiSig = sigs.rsi_divergence || { light: 'unknown', label: '数据缺失' };

    const lights = [mvrvEval.light, wkSig.light, rsiSig.light];
    const greenCount = lights.filter((l) => l === 'green').length;
    const yellowCount = lights.filter((l) => l === 'yellow').length;

    let stageLabel = '0/3 观望';
    let stageCls = '';
    if (greenCount >= 3) {
      stageLabel = '3/3 触发核心建仓区间';
      stageCls = 'green';
    } else if (greenCount === 2) {
      stageLabel = '2/3 准备分批';
      stageCls = 'cyan';
    } else if (greenCount === 1) {
      stageLabel = '1/3 进入关注';
      stageCls = 'yellow';
    }

    return {
      effMvrv,
      mvrvEval,
      mvrvRaw,
      wkSig,
      rsiSig,
      greenCount,
      yellowCount,
      stageLabel,
      stageCls,
    };
  }

  function updateTrancheRowsOnly() {
    const comp = getComputedResonance();
    const ma = bwState.data?.auxiliary?.ma_filter || {};
    const spotPrice = isNum(ma.spot_close_usd) ? Number(ma.spot_close_usd) : null;
    const totalPct = bwState.pcts.reduce((acc, v) => acc + (isNum(v) ? Number(v) : 0), 0);

    let triggeredUsd = 0;
    let triggeredPct = 0;

    DEFAULT_TRANCHES.forEach((tr, idx) => {
      const rowEl = document.getElementById(`bwTrancheRow_${tr.id}`);
      const amtEl = document.getElementById(`bwTrancheAmt_${tr.id}`);
      const btcEl = document.getElementById(`bwTrancheBtc_${tr.id}`);
      const tagEl = document.getElementById(`bwTrancheTag_${tr.id}`);
      const pct = isNum(bwState.pcts[idx]) ? Math.max(0, Number(bwState.pcts[idx])) : 0;
      const usd = (bwState.capitalUsd * pct) / 100;
      const btcEst = spotPrice && spotPrice > 0 ? usd / spotPrice : null;

      let triggered = false;
      let statusLabel = '等待触发';
      let tagCls = 'bw-pill-tag';

      if (tr.kind === 'mvrv') {
        triggered = comp.mvrvEval.light === 'green';
        statusLabel = triggered ? '当前已触发' : '等待 MVRV < 0';
        tagCls = triggered ? 'bw-pill-tag ok' : 'bw-pill-tag';
      } else if (tr.kind === 'g2') {
        triggered = comp.greenCount >= 2;
        statusLabel = triggered ? '当前已触发' : `等待共振 (${comp.greenCount}/2)`;
        tagCls = triggered ? 'bw-pill-tag ok' : 'bw-pill-tag';
      } else if (tr.kind === 'g3') {
        triggered = comp.greenCount >= 3;
        statusLabel = triggered ? '当前已触发' : `等待共振 (${comp.greenCount}/3)`;
        tagCls = triggered ? 'bw-pill-tag ok' : 'bw-pill-tag';
      } else {
        statusLabel = '预留机动仓位';
        tagCls = 'bw-pill-tag warn';
      }

      if (triggered) {
        triggeredUsd += usd;
        triggeredPct += pct;
      }

      if (rowEl) {
        rowEl.classList.toggle('triggered', triggered);
      }
      if (amtEl) amtEl.textContent = fmtUSD(usd, 0);
      if (btcEl) btcEl.textContent = btcEst !== null ? `≈ ${btcEst.toFixed(4)} BTC` : '现价缺失';
      if (tagEl) {
        tagEl.className = tagCls;
        tagEl.textContent = statusLabel;
      }
    });

    const sumBadge = document.getElementById('bwPctSumBadge');
    if (sumBadge) {
      const rounded = Math.round(totalPct * 10) / 10;
      sumBadge.className = Math.abs(rounded - 100) < 0.05 ? 'bw-pill-tag ok' : 'bw-pill-tag warn';
      sumBadge.textContent = Math.abs(rounded - 100) < 0.05
        ? `配比合计: ${rounded}%`
        : `配比合计: ${rounded}% (建议调为 100%)`;
    }

    const summaryEl = document.getElementById('bwCalcSummaryText');
    if (summaryEl) {
      const remUsd = Math.max(0, bwState.capitalUsd - triggeredUsd);
      summaryEl.innerHTML =
        `当前信号已触发投入: <strong style="color:#34d399;">${fmtUSD(triggeredUsd, 0)} (${triggeredPct.toFixed(0)}%)</strong>` +
        ` · 待命 / 预留资金: <strong style="color:#f1f5f9;">${fmtUSD(remUsd, 0)}</strong>`;
    }
  }

  function render() {
    const data = bwState.data;
    if (!data) return;

    const comp = getComputedResonance();
    const { effMvrv, mvrvEval, mvrvRaw, wkSig, rsiSig, greenCount, yellowCount, stageLabel, stageCls } = comp;

    const closedW = wkSig.latest_closed_week || {};
    const unclosedW = wkSig.current_unclosed_week || null;
    const recentW = Array.isArray(wkSig.recent_weeks) ? wkSig.recent_weeks : [];
    const ma = data.auxiliary?.ma_filter || {};
    const fund = data.auxiliary?.funding || {};
    const liq = data.auxiliary?.liquidations_24h || {};
    const apiRef = mvrvRaw.api_reference || {};

    const apiRefText = isNum(apiRef.value)
      ? `公开接口(${apiRef.date || '--'})=${apiRef.value}${apiRef.delayed ? ' (延迟约7天)' : ''}`
      : '公开接口暂不可用';
    let mvrvNote;
    if (bwState.mvrvOverride !== null) {
      mvrvNote = `当前为本地试算值 (${effMvrv})，刷新页面或点“恢复默认”可还原`;
    } else if (mvrvRaw.effective_source === 'bitcoin_data_live') {
      mvrvNote = `来源: bitcoin-data.com 实时日线 (${mvrvRaw.effective_date || '--'})`;
    } else if (mvrvRaw.effective_source === 'cli_override') {
      mvrvNote = `脚本参数覆盖值 (--mvrv, ${mvrvRaw.effective_date || '--'})；${apiRefText}`;
    } else if (mvrvRaw.effective_source === 'env_override') {
      mvrvNote = `环境变量覆盖值 (MVRV_Z_SCORE, ${mvrvRaw.effective_date || '--'})；${apiRefText}`;
    } else if (mvrvRaw.effective_source === 'config_file') {
      mvrvNote = `独立配置文件锚定值 (${mvrvRaw.effective_date || '--'})；${apiRefText}`;
    } else {
      mvrvNote = `默认锚定参考值 ${mvrvRaw.default_reference_value ?? '-0.12'}；${apiRefText}`;
    }

    const scoreNumCls = greenCount >= 3 ? 's3' : (greenCount === 2 ? 's2' : (greenCount === 1 ? 's1' : ''));

    sectionEl.innerHTML = `
      <div class="panel-header">
        <div class="panel-title-group">
          <h2>BTC 底部与现货建仓观察看板 <span class="kpi-tag">独立风控辅助</span></h2>
          <div class="panel-subtitle">三项核心左侧共振信号（估值锚 + 周线出清 + 动量背离）· 辅助趋势过滤与本地分批仓位试算</div>
        </div>
        <div class="controls">
          <span class="pill num" id="bwUpdatedPill">数据更新: ${escapeHtml(fmtUtcToBjt(data.generated_at_utc))}</span>
        </div>
      </div>

      <!-- Top Resonance Score Bar -->
      <div class="bw-resonance-bar">
        <div class="bw-score-group">
          <div class="bw-score-num num ${scoreNumCls}" id="bwScoreCount">${greenCount}/3</div>
          <span class="bw-stage-pill ${stageCls}" id="bwStageBadge">${escapeHtml(stageLabel)}</span>
          <span class="bw-note num">（另含黄灯观察 ${yellowCount} 项 · 仅作纪律观察，缺失值不伪造）</span>
        </div>
        <div class="bw-light-strip">
          <span class="bw-chip"><span class="bw-dot ${mvrvEval.light}"></span><span>1. MVRV Z-Score</span></span>
          <span class="bw-chip"><span class="bw-dot ${wkSig.light}"></span><span>2. 1W 放量阴线</span></span>
          <span class="bw-chip"><span class="bw-dot ${rsiSig.light}"></span><span>3. RSI(14) 底背离</span></span>
        </div>
      </div>

      <!-- 3 Core Signal Cards -->
      <div class="bw-cards-grid">
        <!-- Card 1: MVRV Z-Score -->
        <article class="bw-card is-${mvrvEval.light}" id="bwCardMvrv">
          <div class="bw-card-head">
            <div>
              <div class="bw-card-title">1. 链上估值锚（MVRV Z-Score）</div>
              <div class="bw-card-sub">&lt; 0 绿灯 · 0 ~ 0.30 黄灯 · &gt; 0.30 灰灯</div>
            </div>
            <span class="bw-light-badge ${mvrvEval.light}" id="bwMvrvBadge">
              <span class="bw-dot ${mvrvEval.light}"></span>${lightText(mvrvEval.light)}
            </span>
          </div>
          <div class="bw-main-val num ${mvrvEval.light}" id="bwMvrvVal">
            ${isNum(effMvrv) ? Number(effMvrv).toFixed(2) : '--'}
          </div>
          <div class="bw-meta-rows num">
            <div class="bw-meta-row"><span>判定状态</span><strong>${escapeHtml(mvrvEval.label)}</strong></div>
            <div class="bw-meta-row"><span>数据口径</span><strong style="text-align:right;">${escapeHtml(mvrvNote)}</strong></div>
          </div>
          <div class="bw-override-box">
            <label for="bwMvrvInput" style="color:var(--text-secondary);">本地试算值:</label>
            <input type="number" step="0.01" class="bw-input" id="bwMvrvInput" value="${isNum(effMvrv) ? Number(effMvrv).toFixed(2) : '-0.12'}" aria-label="MVRV Z-Score 手动覆盖试算" />
            <button type="button" class="bw-mini-btn primary" id="bwMvrvApplyBtn">应用试算</button>
            <button type="button" class="bw-mini-btn" id="bwMvrvResetBtn">恢复默认</button>
          </div>
        </article>

        <!-- Card 2: 1W Weekly Capitulation -->
        <article class="bw-card is-${wkSig.light}">
          <div class="bw-card-head">
            <div>
              <div class="bw-card-title">2. 情绪出清（1W 周线放量阴线）</div>
              <div class="bw-card-sub">周线收阴 &amp; 成交量 &ge; 1.8x 20周均量绿灯 · 放量长下影黄灯</div>
            </div>
            <span class="bw-light-badge ${wkSig.light}">
              <span class="bw-dot ${wkSig.light}"></span>${lightText(wkSig.light)}
            </span>
          </div>
          <div class="bw-main-val num ${wkSig.light}">
            ${isNum(closedW.vol_ratio_ma20) ? `${Number(closedW.vol_ratio_ma20).toFixed(2)}x` : '--'}
            <span style="font-size:12px;font-weight:500;color:var(--text-secondary);">最近收盘周 / MA20</span>
          </div>
          <div class="bw-meta-rows num">
            <div class="bw-meta-row">
              <span>已收盘周 (${escapeHtml(closedW.week_start || '--')})</span>
              <strong>${closedW.is_bearish ? '收阴' : '收阳'} (${closedW.body_pct > 0 ? '+' : ''}${closedW.body_pct ?? '--'}%) · 下影 ${isNum(closedW.lower_wick_ratio) ? `${(closedW.lower_wick_ratio * 100).toFixed(0)}%` : '--'}</strong>
            </div>
            <div class="bw-meta-row">
              <span>本周盘中 (${escapeHtml(unclosedW?.week_start || '--')})</span>
              <strong>${unclosedW && isNum(unclosedW.vol_ratio_ma20) ? `${unclosedW.vol_ratio_ma20.toFixed(2)}x · ${unclosedW.is_long_lower_wick ? '长下影' : '常规影线'}` : '待生成'}</strong>
            </div>
            <div class="bw-meta-row"><span>判定结果</span><strong>${escapeHtml(wkSig.label || '--')}</strong></div>
          </div>
          <div class="bw-weeks-strip num">
            ${recentW.map((w) => {
              const cls = `${w.is_bearish ? 'bear' : 'bull'}${w.is_bearish && w.vol_ratio_ma20 >= 1.8 ? ' spike' : ''}`;
              return `
                <div class="bw-week-cell ${cls}" title="${escapeHtml(w.week_start)}: 成交 ${Number(w.volume_btc).toLocaleString('en-US')} BTC">
                  <div>${escapeHtml((w.week_start || '').slice(5))}</div>
                  <div class="bw-week-ratio">${isNum(w.vol_ratio_ma20) ? `${w.vol_ratio_ma20.toFixed(2)}x` : '--'}</div>
                </div>
              `;
            }).join('')}
          </div>
        </article>

        <!-- Card 3: RSI(14) Bullish Divergence -->
        <article class="bw-card is-${rsiSig.light}">
          <div class="bw-card-head">
            <div>
              <div class="bw-card-title">3. 动量衰竭（日/周 RSI14 底背离）</div>
              <div class="bw-card-sub">价格新低但 RSI(14) 未新低(&le;35)绿灯 · RSI&lt;30 超卖黄灯</div>
            </div>
            <span class="bw-light-badge ${rsiSig.light}">
              <span class="bw-dot ${rsiSig.light}"></span>${lightText(rsiSig.light)}
            </span>
          </div>
          <div class="bw-main-val num ${rsiSig.light}">
            1D: ${isNum(rsiSig.daily_rsi14) ? rsiSig.daily_rsi14.toFixed(1) : '--'}
            <span style="font-size:13px;font-weight:600;color:var(--text-secondary);margin-left:8px;">1W: ${isNum(rsiSig.weekly_rsi14) ? rsiSig.weekly_rsi14.toFixed(1) : '--'}</span>
          </div>
          <div class="bw-meta-rows num">
            <div class="bw-meta-row"><span>判定状态</span><strong>${escapeHtml(rsiSig.label || '--')}</strong></div>
            <div style="margin-top:2px;">• ${escapeHtml(renderDivergenceSummary(rsiSig.daily_divergence, `日线(${rsiSig.daily_date || '--'})`))}</div>
            <div>• ${escapeHtml(renderDivergenceSummary(rsiSig.weekly_divergence, `周线(${rsiSig.weekly_date || '--'})`))}</div>
          </div>
        </article>
      </div>

      <!-- Auxiliary Filters + Local Staged Accumulation Discipline Card -->
      <div class="bw-bottom-grid">
        <!-- Left: Auxiliary Filters -->
        <div class="bw-subpanel">
          <div class="bw-subpanel-head">
            <div class="bw-subpanel-title">辅助过滤项参考（右侧确认与衍生品情绪）</div>
            <span class="bw-note">仅作节奏过滤，不参与 0/3 ~ 3/3 评分</span>
          </div>

          <div class="bw-aux-block num">
            <div class="bw-aux-title">
              <span>日线 EMA21 / MA50 站稳状态</span>
              <span class="bw-pill-tag ${ma.above_ema21 && ma.above_ma50 ? 'ok' : (ma.above_ema21 ? 'warn' : '')}">
                ${escapeHtml(ma.label || '--')}
              </span>
            </div>
            <div class="bw-meta-rows">
              <div class="bw-meta-row"><span>现价参考 (${escapeHtml(ma.closed_date || '--')}收盘 ${fmtUSD(ma.closed_price_usd, 0)})</span><strong>${fmtUSD(ma.spot_close_usd, 0)}</strong></div>
              <div class="bw-meta-row">
                <span>日线 EMA21</span>
                <strong>${fmtUSD(ma.ema21_usd, 0)} (${isNum(ma.vs_ema21_pct) ? `${ma.vs_ema21_pct > 0 ? '+' : ''}${ma.vs_ema21_pct}%` : '--'}) · 连续站稳 ${ma.consecutive_closed_days_above_ema21 ?? '--'} 日</strong>
              </div>
              <div class="bw-meta-row">
                <span>日线 MA50</span>
                <strong>${fmtUSD(ma.ma50_usd, 0)} (${isNum(ma.vs_ma50_pct) ? `${ma.vs_ma50_pct > 0 ? '+' : ''}${ma.vs_ma50_pct}%` : '--'}) · 连续站稳 ${ma.consecutive_closed_days_above_ma50 ?? '--'} 日</strong>
              </div>
            </div>
          </div>

          <div class="bw-aux-block num">
            <div class="bw-aux-title">
              <span>24h 合约资金费率与爆仓情绪</span>
              <span class="bw-pill-tag">${escapeHtml(fund.source || '资金费率接口')}</span>
            </div>
            <div class="bw-meta-rows">
              <div class="bw-meta-row">
                <span>当前 8h 资金费率 / 年化</span>
                <strong>${isNum(fund.current_rate_8h_pct) ? `${fund.current_rate_8h_pct > 0 ? '+' : ''}${fund.current_rate_8h_pct.toFixed(4)}%` : '--'} / ${isNum(fund.annualized_pct) ? `${fund.annualized_pct > 0 ? '+' : ''}${fund.annualized_pct.toFixed(2)}%` : '--'}</strong>
              </div>
              <div class="bw-meta-row">
                <span>近 24h 平均 8h 资金费率</span>
                <strong>${isNum(fund.avg_24h_rate_8h_pct) ? `${fund.avg_24h_rate_8h_pct > 0 ? '+' : ''}${fund.avg_24h_rate_8h_pct.toFixed(4)}%` : '--'}</strong>
              </div>
              <div class="bw-meta-row">
                <span>24h 全市场多头爆仓 / 合约 OI</span>
                <strong>${fmtCompactUsd(liq.long_liq_24h_usd)} / ${fmtCompactUsd(liq.futures_oi_usd)}</strong>
              </div>
            </div>
          </div>
        </div>

        <!-- Right: Staged Accumulation Calculator -->
        <div class="bw-subpanel">
          <div class="bw-subpanel-head">
            <div class="bw-subpanel-title">现货分批建仓纪律参考（纯本地试算 · 不写回后端）</div>
            <span class="bw-pill-tag ok" id="bwPctSumBadge">配比合计: 100%</span>
          </div>

          <div class="bw-calc-controls num">
            <div style="display:flex;align-items:center;gap:6px;">
              <label for="bwCapitalInput" style="color:var(--text-secondary);">计划总资金 (USD):</label>
              <input type="number" min="0" step="500" class="bw-input" style="width:110px;" id="bwCapitalInput" value="${bwState.capitalUsd}" aria-label="计划投入资金总额" />
            </div>
            <div class="bw-calc-presets">
              <button type="button" class="bw-mini-btn" data-cap="5000">$5K</button>
              <button type="button" class="bw-mini-btn" data-cap="10000">$10K</button>
              <button type="button" class="bw-mini-btn" data-cap="50000">$50K</button>
              <button type="button" class="bw-mini-btn" data-cap="100000">$100K</button>
              <button type="button" class="bw-mini-btn" id="bwRatioResetBtn">恢复默认配比</button>
            </div>
          </div>

          <div class="bw-tranches num">
            ${DEFAULT_TRANCHES.map((tr, idx) => `
              <div class="bw-tranche-row ${tr.kind === 'reserve' ? 'reserve' : ''}" id="bwTrancheRow_${tr.id}">
                <div>
                  <div class="bw-tranche-name">${escapeHtml(tr.name)}</div>
                  <div class="bw-tranche-cond">${escapeHtml(tr.rule)}</div>
                </div>
                <div class="bw-pct-wrap">
                  <input type="number" min="0" max="100" step="1" class="bw-input bw-pct-input" data-tranche-idx="${idx}" value="${bwState.pcts[idx]}" aria-label="${escapeHtml(tr.name)} 比例" />
                  <span style="color:var(--text-secondary);">%</span>
                </div>
                <div>
                  <div class="bw-alloc-amt" id="bwTrancheAmt_${tr.id}">--</div>
                  <div class="bw-alloc-btc" id="bwTrancheBtc_${tr.id}">--</div>
                </div>
                <div style="text-align:right;">
                  <span class="bw-pill-tag" id="bwTrancheTag_${tr.id}">--</span>
                </div>
              </div>
            `).join('')}
          </div>

          <div class="bw-calc-summary num" id="bwCalcSummaryText">--</div>
        </div>
      </div>

      <div class="bw-note">
        <strong>口径与风控说明：</strong>周线与日线均线/RSI 均以 Binance 现货历史 K 线已收盘数据作正式信号判定（本周未收盘仅作盘中黄灯参考），MVRV Z-Score 免费接口存在约 7 天延迟时保留用户最新参考锚定值 <code>-0.12</code> 并支持本地试算覆盖。以上仅为交易纪律量化参考，不构成任何投资建议。
      </div>
    `;

    bindInteractiveControls();
    updateTrancheRowsOnly();
  }

  function bindInteractiveControls() {
    document.getElementById('bwMvrvApplyBtn')?.addEventListener('click', () => {
      const inp = document.getElementById('bwMvrvInput');
      const v = inp ? Number(inp.value) : NaN;
      if (!Number.isFinite(v)) return;
      bwState.mvrvOverride = v;
      render();
    });

    document.getElementById('bwMvrvResetBtn')?.addEventListener('click', () => {
      bwState.mvrvOverride = null;
      render();
    });

    document.getElementById('bwCapitalInput')?.addEventListener('input', (e) => {
      const val = Number(e.target.value);
      bwState.capitalUsd = Number.isFinite(val) && val >= 0 ? val : 0;
      updateTrancheRowsOnly();
    });

    sectionEl.querySelectorAll('button[data-cap]').forEach((btn) => {
      btn.addEventListener('click', () => {
        const cap = Number(btn.dataset.cap);
        if (!Number.isFinite(cap)) return;
        bwState.capitalUsd = cap;
        const inp = document.getElementById('bwCapitalInput');
        if (inp) inp.value = String(cap);
        updateTrancheRowsOnly();
      });
    });

    sectionEl.querySelectorAll('.bw-pct-input').forEach((inp) => {
      inp.addEventListener('input', (e) => {
        const idx = Number(e.target.dataset.trancheIdx);
        const val = Number(e.target.value);
        if (!Number.isInteger(idx)) return;
        bwState.pcts[idx] = Number.isFinite(val) && val >= 0 ? val : 0;
        updateTrancheRowsOnly();
      });
    });

    document.getElementById('bwRatioResetBtn')?.addEventListener('click', () => {
      bwState.pcts = DEFAULT_TRANCHES.map((t) => t.pct);
      sectionEl.querySelectorAll('.bw-pct-input').forEach((inp) => {
        const idx = Number(inp.dataset.trancheIdx);
        if (Number.isInteger(idx)) inp.value = String(bwState.pcts[idx]);
      });
      updateTrancheRowsOnly();
    });
  }

  async function loadBottomWatch() {
    try {
      const resp = await fetch(`./data/bottom_watch.json?t=${Date.now()}`, { cache: 'no-store' });
      if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
      const payload = await resp.json();
      if (!payload || !payload.signals) throw new Error('bottom_watch.json 结构无效');
      bwState.data = payload;
      render();
    } catch (err) {
      sectionEl.innerHTML = `
        <div class="panel-header">
          <div class="panel-title-group">
            <h2>BTC 底部与现货建仓观察看板</h2>
            <div class="panel-subtitle">暂时无法读取 data/bottom_watch.json（${escapeHtml(err.message)}），不影响页面原有模块正常使用。</div>
          </div>
        </div>
      `;
    }
  }

  document.getElementById('refreshBtn')?.addEventListener('click', () => loadBottomWatch());
  loadBottomWatch();
})();
