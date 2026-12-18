(() => {
  'use strict';
  const sectionEl = document.getElementById('supplyInLossSection');
  if (!sectionEl) return;
  const STATE_LABEL = { S0_NORMAL: ['正常', 's0'], S1_ARMED: ['极端套牢区', 's1'], S2_TRIGGERED: ['开始脱离极端区', 's2'] };
  let data = null, chart = null, rangeDays = 1460;
  const fmt = (v, d = 2) => (v === null || v === undefined || !Number.isFinite(v)) ? '--' : Number(v).toFixed(d);
  const usd = v => (v === null || v === undefined) ? '--' : '$' + Math.round(v).toLocaleString('en-US');

  function render() {
    const c = data.current, m = data.metadata;
    const [label, cls] = STATE_LABEL[c.state] || [c.state, 's0'];
    const trigLine = c.peak_since_arm ? c.peak_since_arm - 7.5 : null;
    sectionEl.innerHTML = `
      <div class="panel-header"><div>
        <h2>图表 I · 套牢盘有多严重（亏损供应占比）</h2>
        <div class="sil-subtitle">多少比例的币成本高于现价（套牢中） · 是否开始脱离底部极端区 · 数据截至 ${c.date} · 收盘 ${usd(c.close)}</div>
      </div>
      <div class="sil-seg" id="silSeg">
        <button data-days="365">1年</button><button data-days="1460" class="active">4年</button><button data-days="99999">全部</button>
      </div></div>
      <div class="sil-cards">
        <div class="sil-card"><div class="sil-label">当前状态</div><span class="sil-badge ${cls}">${label}</span>
          <div class="sil-note">${c.arm_date ? '进入极端区 ' + c.arm_date : ''}${c.trigger_date ? ' · 脱离确认日 ' + c.trigger_date : ''}</div></div>
        <div class="sil-card"><div class="sil-label">套牢的币占比</div><div class="sil-value">${fmt(c.supply_in_loss_pct)}%</div>
          <div class="sil-note">极端线 55%${trigLine ? ' · 脱离线 ' + fmt(trigLine) + '%' : ''}</div></div>
        <div class="sil-card"><div class="sil-label">从最严重时回落了多少</div><div class="sil-value">${fmt(c.dd_pp)} 个百分点</div>
          <div class="sil-note">峰值 ${fmt(c.peak_since_arm)}% · 距脱离确认还差 ${fmt(c.distance_to_trigger_pp)} 个百分点（需持续7日）</div></div>
        <div class="sil-card"><div class="sil-label">涨10%就能解套的币</div><div class="sil-value">${fmt(c.osp_10)}%</div>
          <div class="sil-note">成本在现价上方10%内 · 20%内 ${fmt(c.osp_20)}% · 50%内 ${fmt(c.osp_50)}%</div></div>
        <div class="sil-card"><div class="sil-label">被动解套参考价</div><div class="sil-value">${usd(c.passive_unlock_prices.L50)}</div>
          <div class="sil-note">套牢占比降到50%（假设没人买卖）· 降到45% 需 ${usd(c.passive_unlock_prices.L45)}</div></div>
      </div>
      <div class="sil-chart-wrap"><canvas id="silChart" title="滚轮缩放 · 拖拽平移 · 双击重置"></canvas></div><div class="sil-footnote">操作：鼠标滚轮缩放时间轴 · 按住拖拽平移 · 双击重置 · 手机双指缩放</div>
      <div class="sil-events">历史事件：${data.events.slice(-8).map(e => `${e.date} ${{ARMED:'进入极端区',TRIGGERED:'脱离确认',INVALIDATED:'确认失败（创新低）',EPISODE_END_L45:'套牢基本消化'}[e.event] || e.event}（套牢占比 ${fmt(e.L,1)}%）`).join(' · ')}</div>
      <div class="sil-footnote">怎么看：套牢占比是成本高于现价的币占总供应的比例。超过 55% 说明市场进入历史熊市底部才有的极端套牢状态；之后套牢占比从最高点回落 7.5 个百分点并保持 7 天，说明价格反弹已穿过密集成本带、套牢占比开始回落——精确分解显示 2018/2022 这段回落几乎全是涨价带来的被动解套，不是套牢盘换手消化完成（2014/2018/2022 三次熊市都在底部后 11–40 天出现，且之后 90 天没再创新低；2020 年 3 月是疫情闪崩，单独看）。若确认后 90 天内价格又创出新低，则本次确认失败。2026 年是第一次事前验证，结论未定，不作交易信号。数据源：Explore21（CC BY 4.0）percent-supply-in-profit 与 cost-basis-distribution，成本为最后移动日收盘价口径，非实体调整。</div>`;
    sectionEl.querySelectorAll('#silSeg button').forEach(b => b.addEventListener('click', () => {
      rangeDays = Number(b.dataset.days);
      sectionEl.querySelectorAll('#silSeg button').forEach(x => x.classList.toggle('active', x === b));
      draw();
    }));
    draw();
    const cv = document.getElementById('silChart');
    if (cv) cv.addEventListener('dblclick', () => { if (chart && chart.resetZoom) chart.resetZoom(); });
  }
  function draw() {
    const rows = data.series.slice(-rangeDays);
    const trig = data.current.peak_since_arm ? data.current.peak_since_arm - 7.5 : null;
    if (chart) chart.destroy();
    chart = new Chart(document.getElementById('silChart'), {
      type: 'line',
      data: { labels: rows.map(r => r.date), datasets: [
        { label: '套牢的币占比 %', data: rows.map(r => r.supply_in_loss_pct), borderColor: '#f59e0b', backgroundColor: 'rgba(245,158,11,.12)', fill: true, pointRadius: 0, borderWidth: 1.6, yAxisID: 'y' },
        { label: '极端线 55%', data: rows.map(() => 55), borderColor: 'rgba(148,163,184,.7)', borderDash: [5,5], pointRadius: 0, borderWidth: 1, yAxisID: 'y' },
        ...(trig ? [{ label: '脱离确认线', data: rows.map(() => trig), borderColor: 'rgba(52,211,153,.8)', borderDash: [3,3], pointRadius: 0, borderWidth: 1, yAxisID: 'y' }] : []),
        { label: 'BTC 收盘 (USD, log)', data: rows.map(r => r.close), borderColor: 'rgba(96,165,250,.75)', pointRadius: 0, borderWidth: 1.2, yAxisID: 'y1' },
      ]},
      options: { responsive: true, maintainAspectRatio: false, interaction: { mode: 'index', intersect: false },
        scales: { x: { ticks: { maxTicksLimit: 8, color: '#64748b' }, grid: { color: 'rgba(51,65,85,.35)' } },
          y: { min: 0, max: 70, ticks: { color: '#fbbf24', callback: v => v + '%' }, grid: { color: 'rgba(51,65,85,.35)' } },
          y1: { type: 'logarithmic', position: 'right', ticks: { color: '#60a5fa' }, grid: { drawOnChartArea: false } } },
        plugins: { legend: { labels: { color: '#94a3b8', boxWidth: 14 } },
          zoom: { zoom: { wheel: { enabled: true, speed: 0.08 }, pinch: { enabled: true }, mode: 'x' },
                  pan: { enabled: true, mode: 'x' },
                  limits: { x: { minRange: 14 } } } } }
    });
  }
  function loadScript(src) { return new Promise((res, rej) => { const el = document.createElement('script'); el.src = src; el.onload = res; el.onerror = rej; document.head.appendChild(el); }); }
  const zoomReady = (async () => {
    try {
      if (!window.Hammer) await loadScript('https://cdn.jsdelivr.net/npm/hammerjs@2.0.8/hammer.min.js');
      if (!window.ChartZoom) await loadScript('https://cdn.jsdelivr.net/npm/chartjs-plugin-zoom@2.0.1/dist/chartjs-plugin-zoom.min.js');
      if (window.ChartZoom) Chart.register(window.ChartZoom);
    } catch (e) { /* zoom optional, chart still renders */ }
  })();
  fetch('./data/supply_in_loss.json?t=' + Date.now())
    .then(r => { if (!r.ok) throw new Error(r.status); return r.json(); })
    .then(async j => { data = j; await zoomReady; render(); })
    .catch(e => { sectionEl.innerHTML = '<div class="sil-footnote">套牢盘数据加载失败：' + e.message + '</div>'; });
})();
