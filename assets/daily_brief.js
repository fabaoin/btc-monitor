(() => {
  'use strict';

  const sectionEl = document.getElementById('dailyBriefSection');
  if (!sectionEl) return;

  function escapeHtml(str) {
    return String(str ?? '')
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;')
      .replace(/'/g, '&#39;');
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

  function fmtCompactUsd(val, showSign = true) {
    if (val === null || val === undefined || !Number.isFinite(Number(val))) return '--';
    const num = Number(val);
    const sign = showSign && num > 0 ? '+' : (num < 0 ? '-' : '');
    const a = Math.abs(num);
    if (a >= 1e9) return `${sign}$${(a / 1e9).toFixed(2)}B`;
    if (a >= 1e6) return `${sign}$${(a / 1e6).toFixed(2)}M`;
    if (a >= 1e3) return `${sign}$${(a / 1e3).toFixed(1)}K`;
    return `${sign}$${a.toFixed(0)}`;
  }

  function renderBrief(payload) {
    const m = payload.metrics || {};
    const mode = payload.mode || 'rule_fallback';
    const isAi = mode === 'gemini' || mode === 'gemini_cached';
    const badgeLabel = mode === 'gemini'
      ? `Gemini AI · ${payload.model || 'Flash'}`
      : (mode === 'gemini_cached'
          ? `Gemini 缓存 · ${payload.model || 'Flash'}`
          : '规则降级摘要 · 确定性指标');

    const priceStr = Number.isFinite(m.btc_price_usd)
      ? `$${Number(m.btc_price_usd).toLocaleString('en-US', { maximumFractionDigits: 0 })}`
      : '--';
    const chgVal = Number.isFinite(m.btc_change_24h_pct) ? m.btc_change_24h_pct : null;
    const chgClass = chgVal === null ? '' : (chgVal >= 0 ? 'pos' : 'neg');
    const chgStr = chgVal !== null ? ` (${chgVal > 0 ? '+' : ''}${chgVal.toFixed(2)}%)` : '';

    const gainStr = m.urpd_top_gain_band && Number.isFinite(m.urpd_top_gain_btc)
      ? `${m.urpd_top_gain_band} (+${Number(m.urpd_top_gain_btc).toLocaleString('en-US')} BTC)`
      : '--';
    const lossStr = m.urpd_top_loss_band && Number.isFinite(m.urpd_top_loss_btc)
      ? `${m.urpd_top_loss_band} (${Number(m.urpd_top_loss_btc).toLocaleString('en-US')} BTC)`
      : '--';

    const etfVal = Number.isFinite(m.etf_net_flow_usd) ? m.etf_net_flow_usd : null;
    const etfClass = etfVal === null ? '' : (etfVal >= 0 ? 'pos' : 'neg');
    const etfStr = etfVal !== null ? `${fmtCompactUsd(etfVal)} (${m.etf_date || '--'})` : '--';

    const cvdCum = Number.isFinite(m.spot_cvd_btc)
      ? `${m.spot_cvd_btc > 0 ? '+' : ''}${Number(m.spot_cvd_btc).toLocaleString('en-US', { maximumFractionDigits: 0 })} BTC`
      : '--';

    const oiStr = Number.isFinite(m.futures_oi_usd) ? fmtCompactUsd(m.futures_oi_usd, false) : '--';
    const oiChg = Number.isFinite(m.futures_oi_change_24h_pct)
      ? ` (${m.futures_oi_change_24h_pct > 0 ? '+' : ''}${m.futures_oi_change_24h_pct.toFixed(2)}%)`
      : '';

    sectionEl.innerHTML = `
      <div class="brief-card">
        <div class="brief-head">
          <div class="brief-title">
            <span>🤖 每日 AI 盘面提示</span>
            <span class="brief-badge ${isAi ? '' : 'fallback'}">${escapeHtml(badgeLabel)}</span>
          </div>
          <div class="brief-meta num">
            <span>截面日期: ${escapeHtml(payload.as_of_date || '--')}</span>
            <span>·</span>
            <span>生成时间: ${escapeHtml(fmtUtcToBjt(payload.generated_at_utc))}</span>
          </div>
        </div>
        <p class="brief-summary">${escapeHtml(payload.summary_zh || '暂无盘面摘要')}</p>
        <div class="brief-pills num">
          <span class="brief-pill">BTC 现价: <strong class="${chgClass}">${escapeHtml(priceStr + chgStr)}</strong></span>
          <span class="brief-pill">URPD 最大增筹: <strong class="pos">${escapeHtml(gainStr)}</strong></span>
          <span class="brief-pill">URPD 最大减筹: <strong class="neg">${escapeHtml(lossStr)}</strong></span>
          <span class="brief-pill">ETF 净流: <strong class="${etfClass}">${escapeHtml(etfStr)}</strong></span>
          <span class="brief-pill">现货累计 CVD: <strong>${escapeHtml(cvdCum)}</strong></span>
          <span class="brief-pill">合约总 OI: <strong>${escapeHtml(oiStr + oiChg)}</strong></span>
        </div>
        <div class="brief-foot">
          <span>${escapeHtml(payload.disclaimer || '普通 URPD（非实体调整口径），仅作客观数据观察，不构成投资建议。')}</span>
          <span class="num">${isAi ? '由 Gemini API 基于确定性指标生成' : '未启用 Gemini API Key，当前展示规则引擎降级摘要'}</span>
        </div>
      </div>
    `;
  }

  function renderFallback(errMsg) {
    sectionEl.innerHTML = `
      <div class="brief-card">
        <div class="brief-head">
          <div class="brief-title">
            <span>🤖 每日 AI 盘面提示</span>
            <span class="brief-badge fallback">暂未加载到摘要文件</span>
          </div>
        </div>
        <p class="brief-summary">当前未能读取 data/daily_brief.json（${escapeHtml(errMsg)}）。不影响下方各行情图表与实时指标显示。</p>
      </div>
    `;
  }

  async function loadDailyBrief() {
    try {
      const resp = await fetch(`./data/daily_brief.json?t=${Date.now()}`, { cache: 'no-store' });
      if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
      const payload = await resp.json();
      if (!payload || !payload.summary_zh) throw new Error('daily_brief.json 内容为空');
      renderBrief(payload);
    } catch (err) {
      renderFallback(err.message);
    }
  }

  document.getElementById('refreshBtn')?.addEventListener('click', () => loadDailyBrief());
  loadDailyBrief();
})();
