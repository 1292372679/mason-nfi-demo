# ETHUSDT Grid Engine V2.0 — LOCAL PAPER + BINANCE LIVE MARKET DATA

启动日志五项：
```
MODE: LOCAL PAPER
MARKET DATA: BINANCE LIVE
TRADING EXECUTION: LOCAL SIMULATION
BINANCE API KEY: NOT REQUIRED
REAL ORDERS: DISABLED
```
- 行情：Binance USDT-M 公开 WebSocket（ethusdt@aggTrade + depth5@100ms + markPrice@1s），断线退避重连；WS 不通时 REST 轮询 fallback（ticker/price + depth + premiumIndex）。只读行情，永不向 Binance 发下单/撤单/账户请求，无 API Key。
- 执行：本地 PAPER 引擎模拟撮合，成交标注 PAPER SIMULATED。行情超时（默认10秒无 tick）暂停新开仓。
- 核心：engine.py 为 V2.0 源码原文，算法参数未改（capital=1000、±1%/100格、window=3、Maker费0.02%、净敞口15%、回撤10%/日亏3%熔断）。p0=首次启动 Binance 实时价锚定，持久化 /data/state.json。
- 每分钟输出运行状态日志；每日统计报告写 /data/daily-report-YYYY-MM-DD.json。
- /status：模式五项、行情源/WS状态/tick年龄、挂单、持仓（含止盈）、权益、Maker/Taker费、资金费、Net Delta、最近20笔事件、健康检查。
- Railway：分支 eth-grid，Root Directory=eth-grid，EU West（Binance 公开行情可用区），Volume 挂 /data。
