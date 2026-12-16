(() => {
  'use strict';
  const sectionEl = document.getElementById('supplyInLossSection');
  if (!sectionEl) return;
  const STATE_LABEL = { S0_NORMAL: ['S0 常态', 's0'], S1_ARMED: ['S1 武装 · 极端亏损区', 's1'], S2_TRIGGERED: ['S2 触发候选 · 脱离极端区', 's2'] };
  let data = null, chart = null, rangeDays = 1460;
  const fmt = (v, d = 2) => (v === null || v === undefined || !Number.isFinite(v)) ? '--' : Number(v).toFixed(d);
  const usd = v => (v === null || v === undefined) ? '--' : '$' + Math.round(v).toLocaleString('en-US');

  function render() {
    const c = data.current, m = data.metadata;
    const [label, cls] = STATE_LABEL[c.state] || [c.state, 's0'];
    const trigLine = c.peak_since_arm ? c.peak_since_arm - 7.5 : null;
    sectionEl.innerHTML = `
      <div class="panel-header"><div>
        <h2>图表 G · 套牢盘状态机（Supply in Loss）</h2>
        <div class="sil-subtitle">亏损供应占比武装/触发规则 · 数据截至 ${c.date} · 收盘 ${usd(c.close)}</div>
      </div>
      <div class="sil-seg" id="silSeg">
        <button data-days="365">1年</button><button data-days="1460" class="active">4年</button><button data-days="99999">全部</button>
      </div></div>
      <div class="sil-cards">
        <div class="sil-card"><div class="sil-label">当前状态</div><span class="sil-badge ${cls}">${label}</span>
          <div class="sil-note">${c.arm_date ? '武装日 ' + c.arm_date : ''}${c.trigger_date ? ' · 触发日 ' + c.trigger_date : ''}</div></div>
        <div class="sil-card"><div class="sil-label">亏损供应占比 L</div><div class="sil-value">${fmt(c.supply_in_loss_pct)}%</div>
          <div class="sil-note">武装线 55%${trigLine ? ' · 触发线 ' + fmt(trigLine) + '%' : ''}</div></div>
        <div class="sil-card"><div class="sil-label">自峰值回落</div><div class="sil-value">${fmt(c.dd_pp)} pp</div>
          <div class="sil-note">峰值 ${fmt(c.peak_since_arm)}% · 距触发还差 ${fmt(c.distance_to_trigger_pp)} pp（需持续7日）</div></div>
        <div class="sil-card"><div class="sil-label">上方套牢 OSP</div><div class="sil-value">${fmt(c.osp_10)}%</div>
          <div class="sil-note">成本在现价上方10%内 · 20%内 ${fmt(c.osp_20)}% · 50%内 ${fmt(c.osp_50)}%</div></div>
        <div class="sil-card"><div class="sil-label">被动解套参考价</div><div class="sil-value">${usd(c.passive_unlock_prices.L50)}</div>
          <div class="sil-note">L→50%（分布不变）· L→45% 需 ${usd(c.passive_unlock_prices.L45)}</div></div>
      </div>
      <div class="sil-chart-wrap"><canvas id="silChart"></canvas></div>
      <div class="sil-events">历史事件：${data.events.slice(-8).map(e => `${e.date} ${{ARMED:'武装',TRIGGERED:'触发',INVALIDATED:'失效',EPISODE_END_L45:'周期结束'}[e.event] || e.event}（L=${fmt(e.L,1)}%）`).join(' · ')}</div>
      <div class="sil-footnote">规则：L&gt;55% 武装；L 自滚动峰值回落 ≥7.5pp 持续7日触发；触发后90日内收盘创周期新低则失效。参数于 2026-12-16 冻结，历史样本 n=3 个熊市周期（2014/2018/2022 零失效，2020-03 为 SHOCK 单独看待），2026 为独立验证中，未经验证不作交易信号。数据源：Explore21（CC BY 4.0）percent-supply-in-profit 与 cost-basis-distribution，成本为最后移动日收盘价口径，非实体调整。</div>`;
    sectionEl.querySelectorAll('#silSeg button').forEach(b => b.addEventListener('click', () => {
      rangeDays = Number(b.dataset.days);
      sectionEl.querySelectorAll('#silSeg button').forEach(x => x.classList.toggle('active', x === b));
      draw();
    }));
    draw();
  }
  function draw() {
    const rows = data.series.slice(-rangeDays);
    const trig = data.current.peak_since_arm ? data.current.peak_since_arm - 7.5 : null;
    if (chart) chart.destroy();
    chart = new Chart(document.getElementById('silChart'), {
      type: 'line',
      data: { labels: rows.map(r => r.date), datasets: [
        { label: '亏损供应占比 L %', data: rows.map(r => r.supply_in_loss_pct), borderColor: '#f59e0b', backgroundColor: 'rgba(245,158,11,.12)', fill: true, pointRadius: 0, borderWidth: 1.6, yAxisID: 'y' },
        { label: '武装线 55%', data: rows.map(() => 55), borderColor: 'rgba(148,163,184,.7)', borderDash: [5,5], pointRadius: 0, borderWidth: 1, yAxisID: 'y' },
        ...(trig ? [{ label: '当前触发线', data: rows.map(() => trig), borderColor: 'rgba(52,211,153,.8)', borderDash: [3,3], pointRadius: 0, borderWidth: 1, yAxisID: 'y' }] : []),
        { label: 'BTC 收盘 (USD, log)', data: rows.map(r => r.close), borderColor: 'rgba(96,165,250,.75)', pointRadius: 0, borderWidth: 1.2, yAxisID: 'y1' },
      ]},
      options: { responsive: true, maintainAspectRatio: false, interaction: { mode: 'index', intersect: false },
        scales: { x: { ticks: { maxTicksLimit: 8, color: '#64748b' }, grid: { color: 'rgba(51,65,85,.35)' } },
          y: { min: 0, max: 70, ticks: { color: '#fbbf24', callback: v => v + '%' }, grid: { color: 'rgba(51,65,85,.35)' } },
          y1: { type: 'logarithmic', position: 'right', ticks: { color: '#60a5fa' }, grid: { drawOnChartArea: false } } },
        plugins: { legend: { labels: { color: '#94a3b8', boxWidth: 14 } } } }
    });
  }
  fetch('./data/supply_in_loss.json?t=' + Date.now())
    .then(r => { if (!r.ok) throw new Error(r.status); return r.json(); })
    .then(j => { data = j; render(); })
    .catch(e => { sectionEl.innerHTML = '<div class="sil-footnote">套牢盘数据加载失败：' + e.message + '</div>'; });
})();
