# BTC Monitor

自动化比特币市场核心指标采集与增量更新流水线（第一阶段：数据采集与 GitHub Actions 自动化，全免费公开接口，无需 API Key）。

## 目录结构

```text
.
├── .github/
│   └── workflows/
│       ├── update.yml          # GitHub Actions 定时与手动更新工作流（核心 4 项指标）
│       └── update_heatmap.yml  # GitHub Actions 订单簿热力图独立采集工作流
├── index.html                  # 纯前端交易终端仪表盘（Chart.js + Canvas 订单簿热力图）
├── scripts/
│   ├── fetch_data.py               # 核心 4 项指标采集、去重、增量 CVD 与容错脚本
│   └── fetch_orderbook_heatmap.py  # Blockmetric 多交易所订单簿热力图独立采集脚本
├── data/
│   ├── data.json                   # 核心 4 项指标标准化市场数据（原子写入）
│   └── orderbook_heatmap.json      # 多交易所订单簿热力图历史快照（原子写入）
├── requirements.txt            # Python 依赖
└── README.md
```

## 指标与数据源说明

### 1. BTC 价格（OHLCV）
- **Binance `BTCUSDT`**：优先通过 `https://data-api.binance.vision`（并在必要时回退 `https://api.binance.com`）采集日线（`1d`，覆盖最近 180+ 天）与小时线（`1h`，覆盖最近 7+ 天）。
- **Coinbase `BTC-USD`**：通过 `https://api.exchange.coinbase.com/products/BTC-USD/candles` 采集日线（`granularity=86400`）与小时线（`granularity=3600`），并按官方 `[time, low, high, open, close, volume]` 列顺序解析。

### 2. Coinbase 溢价（近似 USD/USDT 溢价）
- **计算公式**：
  `((Coinbase BTC-USD) - (Binance BTC-USDT)) / (Binance BTC-USDT) × 100%`
- **重要说明**：**这是近似 USD/USDT 溢价**（未额外引入 USDT/USD 汇率换算），在 `data/data.json` 的 `coinbase_premium.is_approximate_usd_usdt_premium` 及 `note` 字段中均有明确标注。
- **时间粒度**：
  - 小时线：记录每小时收盘溢价，作为日内最高/最低溢价参考；
  - 日线：记录每日收盘溢价，同时聚合当日小时线的 `intraday_high_premium_pct` 与 `intraday_low_premium_pct`。

### 3. 现货 CVD（累计成交量 Delta）
- **买卖方向定义**：严格遵循 Binance 逐笔成交流规约：
  - `m = false`（买方为主动吃单方）→ 主动买入（`+qty`）
  - `m = true`（买方为挂单方，即卖方为主动吃单方）→ 主动卖出（`-qty`）
- **近期逐笔精度与断点续采**：
  - 使用 Binance 现货 `/api/v3/aggTrades` 接口采集近期逐笔成交，并在 `cvd.state.last_agg_trade_id` 中持久化最后处理的 `aggTradeId`；
  - 后续每次运行从 `last_agg_trade_id + 1` 增量续采并按 `aggTradeId` 严格去重，绝不重复计算。
- **180 天历史回补与衔接机制**：
  - 优先探测 Binance 官方公开历史归档（`https://data.binance.vision/data/spot/daily/aggTrades/BTCUSDT/`）；
  - 若归档下载速度/耗时超出预设预算，则自动回退使用 Binance K 线底层撮合字段 `taker_buy_base_asset_volume`（`净主动成交量 = 2 * taker_buy - volume`）回补历史基准，并在 `metadata.sources.cvd` 中记录实际数据源与覆盖日期；
  - 小时边界严格单源衔接（`agg_window_start_utc` 之前使用 1h K 线撮合字段，之后使用 `aggTrades` 逐笔聚合同步累加），绝不重复叠加；
  - `cumulative_cvd_btc` 从历史起始日持续增量累加，**绝不每日清零重算**。

### 4. BTC 现货 ETF 净流入
- **数据源**：`https://www.tftc.io/bitcoin-etf-flows/data.json`
- **字段提取**：提取每日总净流入（`total_net_flow_usd`）、原始厂商汇总值（`vendor_net_flow_usd`）、总净资产、各独立 ETF（如 `IBIT`、`FBTC`、`BITB`、`ARKB`、`GBTC` 等）分项净流入，并保留来源、单位及最后更新时间。

## 数据质量与容错机制

- **严禁伪造数据**：所有数据均来自上述公开实时/历史接口。
- **严格缺失值语义**：缺失数据统一记为 `null`，绝不使用 `0` 替代缺失。
- **故障隔离**：任一数据源请求失败、限流或结构异常时，保留 `data/data.json` 中该指标的上次有效数据，并在 `metadata.sources` 中记录状态与错误信息，不中断整体流程。
- **幂等去重**：日线按 `date`、小时线按 `timestamp`、逐笔成交按 `aggTradeId` 严格去重并升序排列。

## 自动化调度与本地运行

- **GitHub Actions**（[`.github/workflows/update.yml`](.github/workflows/update.yml)）：
  - 每 4 小时错峰自动运行一次（`cron: '17 */4 * * *'`，对应北京时间 `00:17 / 04:17 / 08:17 / 12:17 / 16:17 / 20:17`），支持手动 `workflow_dispatch` 触发；
  - 配置 `concurrency` 并发保护（`cancel-in-progress: false`），仅在 `data/data.json` 发生变更时自动提交并推送到 `main`。
- **本地运行**：
  ```bash
  pip install -r requirements.txt
  python scripts/fetch_data.py
  ```

## 第二阶段：前端仪表盘与 GitHub Pages 部署

- **纯前端实现**（[`index.html`](index.html)）：基于原生 HTML/CSS/JavaScript 与 Chart.js CDN 构建，深色交易终端风格，兼容桌面端与移动端自适应展示。
- **自动刷新与时间透明**：页面加载即读取 `./data/data.json`（带防缓存参数），并每 5 分钟自动重新拉取；顶部清晰展示全局生成时间及 Binance、Coinbase、CVD 逐笔、ETF 各模块独立时间戳。
- **核心看板内容**：
  - 顶部 5 张行情卡片：BTC 最新价格、24H 涨跌幅、Coinbase 近似 USD/USDT 溢价、最新现货 CVD、ETF 最新净流入（严格标注实际交易日期）。
  - 4 个交互图表：BTC 价格走势（7d/30d/90d/180d/全部，日线/小时线）、Coinbase 溢价（正负分色 + 0% 基准线）、现货 CVD（虚线蓝色“K线历史估算”与实线紫色“aggTrades 逐笔真实/混合衔接”严格分轨，并标注琥珀色竖线衔接点）、BTC 现货 ETF 净流入（总净流入 / 单只分项 / 主要堆叠切换）。
  - 底部背离监测区：基于最近 7 天与 14 天样本独立监测 4 类盘面背离观察信号（仅作盘面观察，不构成单一抄底结论；样本或字段不足时明确显示“数据不足”）。
- **开启 GitHub Pages**：
  1. 打开仓库 **Settings → Pages**；
  2. 在 **Build and deployment → Source** 选择 **Deploy from a branch**；
  3. **Branch** 选择 `main`，目录选择 `/ (root)`，点击 **Save**；
  4. 等待约 1~2 分钟即可通过 `https://fabaoin.github.io/btc-monitor/` 访问实时看板（本地预览请使用 `python -m http.server 8765`，避免 `file://` 跨域限制）。

## 第三阶段：多交易所 BTC 订单簿热力图（独立模块）

- **数据源与鉴权**：使用 Blockmetric `GET https://api.blockmetric.io/v1/orderbook/BTC?hours=720`（最近 30 天历史），通过 GitHub Actions Secret `BLOCKMETRIC_API_KEY` 在服务端以 `Authorization: Bearer <KEY>` 请求头传入，绝不暴露给浏览器或写入仓库文件。
- **采集脚本与独立工作流**：
  - 采集脚本 [`scripts/fetch_orderbook_heatmap.py`](scripts/fetch_orderbook_heatmap.py) 独立写入 `data/orderbook_heatmap.json`，不触碰既有 `data/data.json`。
  - 工作流 [`.github/workflows/update_heatmap.yml`](.github/workflows/update_heatmap.yml) 每 4 小时运行一次（`cron: '29 */4 * * *'`），支持 `workflow_dispatch` 手动触发；API 异常时自动保留上一次有效历史快照，不写入空数据覆盖。
- **实测数据结构、维度与单位**：
  - **矩阵维度顺序**：`time_price`（即 `[time][price]`，行长度等于 `times.length`，列长度等于 `prices.length`；全市场聚合矩阵实测为 `181 × 78`，时间间隔 4 小时，价格步长 `$500`）。
  - **数值单位**：由 API 返回的 `heatmap.maxUsd` 与 `data.depth` (`bidUsd`/`askUsd`) 明确证实为 **USD**。
  - **交易所拆分支持**：经实测 Blockmetric 支持 `?venue=` 单交易所筛选，当前采集 **全部交易所**（10 家汇总）及 `Hyperliquid`、`Binance`、`Bybit`、`Gate`、`Lighter` 5 家独立矩阵；若某交易所早期无数据，前端以斜线空档标示。
- **前端展示**（[`index.html`](index.html) 图表 E）：基于高分屏 Canvas 2D 离屏缓存渲染，支持 24 小时 / 3 天 / 7 天 / 14 天 / 30 天范围筛选、交易所切换、Bid / Ask / 买卖同显切换、当前 BTC 现价参考线以及悬停十字光标详情提示。
