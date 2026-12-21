#!/usr/bin/env python3
"""网格加刹车版 · SOL 模拟盘 (paper trading only).

大白话说明:
  这是一个自动摆摊机器人。SOL 价格每跌 1% 就买入 100 USDT, 每涨 1% 就卖出
  100 USDT, 来回赚差价。带两个刹车:
    1) 仓位上限: 手里仓位最多值 2000 USDT, 满了不许再加仓;
    2) 趋势暂停: 最近 14 天跌超 10% 就不许再买 (只许卖), 涨超 10% 就
       不许再卖 (只许买)。被刹车拦下的那一格直接跳过, 网格跟着价格走。

安全边界:
  - 纯模拟。只读 OKX 公开行情接口, 没有任何交易所密钥, 绝不下真实订单。
  - 逻辑与回测模型 ~/workspace/fmz-grid-blackbox/simulate.py 一致:
    几何网格 (每格 1%), 锚点价起步, 涨穿上一格卖、跌穿下一格买,
    K 线内路径按 开盘->最高/最低->收盘 的顺序走。
  - 手续费按 taker 0.05%/笔模拟扣除; 资金费率在 OKX 结算时点按
    realizedRate 计入 (用结算时附近的价格估算, 是简化处理)。
  - 14 天趋势用 4 小时 K 线算: 当前价和 14 天前收盘价比。

状态存 /data/state.json (Railway Volume), 没有 /data 时存本地 state.json。
重启后会回放错过的 1 分钟 K 线, 不会漏单也不会重复下单。
"""
import bisect
import json
import math
import os
import sys
import threading
import time
import urllib.request
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# ---- 策略参数 (C 版, 与回测一致, 不要随手改) ----
INST = "SOL-USDT-SWAP"
START_EQUITY = 2000.0        # 模拟本金 USDT
GRID_VALUE = 100.0           # 每格买卖 100 USDT
SPACING = 0.01               # 网格间距 1%
CAP_NOTIONAL = 2000.0        # 仓位上限: 净仓位名义价值最多 2000 USDT
TREND_THRESHOLD = 0.10       # 14 天涨跌超 10% 触发趋势暂停
TREND_DAYS = 14
FEE_RATE = 0.0005            # 手续费 0.05%/笔
POLL_SECONDS = int(os.environ.get("POLL_SECONDS", "60"))
STATE_PATH = os.environ.get("STATE_PATH") or (
    "/data/state.json" if os.path.isdir("/data") else "state.json")
OKX = "https://www.okx.com"

STATUS = {"running": True, "error": None}


def log(*a):
    print(datetime.now(timezone.utc).isoformat(), *a, flush=True)


def iso(ts_ms):
    return datetime.fromtimestamp(ts_ms / 1000, timezone.utc).isoformat()


def get_json(url):
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.loads(r.read())


# ---------------------------------------------------------------- 网格引擎
class GridEngine:
    """纯逻辑, 不碰网络。state 是可 JSON 序列化的 dict。"""

    def __init__(self, state):
        self.s = state

    @classmethod
    def fresh(cls, anchor_price, now_ms):
        return cls({
            "anchor_price": anchor_price,
            "k": 0,                      # 当前价格带编号, 0 = 锚点价附近
            "pos_qty": 0.0,              # 仓位数量 (SOL), 正=做多 负=做空
            "avg_entry": None,           # 平均开仓价 (算浮盈用)
            "cash_flow": 0.0,            # 累计现金流 (不含本金), 权益=本金+现金流+仓位市值
            "fees_total": 0.0,
            "funding_total": 0.0,
            "trades": 0,
            "blocked_cap": 0,
            "blocked_trend": 0,
            "recent_trades": [],
            "last_candle_ts": None,
            "last_funding_ts": now_ms,   # 启动前的资金费不追溯
            "started_at": iso(now_ms),
            "liquidated": False,
        })

    def level(self, k):
        return self.s["anchor_price"] * math.exp(k * math.log1p(SPACING))

    def equity(self, mark):
        return START_EQUITY + self.s["cash_flow"] + self.s["pos_qty"] * mark

    def _record(self, ts_ms, side, price, qty, reason, executed):
        self.s["recent_trades"].append({
            "time": iso(ts_ms),
            "side": "buy" if side > 0 else "sell",
            "side_cn": "买入" if side > 0 else "卖出",
            "price": round(price, 4),
            "qty": round(abs(qty), 6),
            "value_usdt": round(abs(qty) * price, 2),
            "reason": reason,
            "executed": executed,
        })
        self.s["recent_trades"] = self.s["recent_trades"][-50:]

    def trade(self, side, price, ts_ms, trend_state):
        """side +1 买 / -1 卖。刹车逻辑与回测模型 trade() 完全一致。"""
        s = self.s
        qty = GRID_VALUE / price * side
        increasing = abs(s["pos_qty"] + qty) > abs(s["pos_qty"]) + 1e-12
        if increasing and trend_state != 0:
            if (trend_state < 0 and side > 0) or (trend_state > 0 and side < 0):
                s["blocked_trend"] += 1
                reason = ("跌势太凶，刹车拦下，不再买入" if side > 0
                          else "涨势太凶，刹车拦下，不再卖出")
                self._record(ts_ms, side, price, qty, reason, False)
                return False
        if increasing and abs(s["pos_qty"] + qty) * price > CAP_NOTIONAL:
            s["blocked_cap"] += 1
            self._record(ts_ms, side, price, qty,
                         "仓位已满，刹车拦下，不再加仓", False)
            return False
        # 平均开仓价维护 (只为展示浮盈, 不影响权益计算)
        old = s["pos_qty"]
        if old == 0 or (old > 0) == (qty > 0):
            total = abs(old) + abs(qty)
            s["avg_entry"] = ((s["avg_entry"] or price) * abs(old)
                              + price * abs(qty)) / total
        elif abs(qty) > abs(old):
            s["avg_entry"] = price      # 反手了, 新仓按成交价
        s["pos_qty"] += qty
        if abs(s["pos_qty"]) < 1e-12:
            s["pos_qty"] = 0.0
            s["avg_entry"] = None
        s["cash_flow"] -= qty * price
        fee = abs(qty * price) * FEE_RATE
        s["cash_flow"] -= fee
        s["fees_total"] += fee
        s["trades"] += 1
        reason = "跌到网格线，买入一点" if side > 0 else "涨到网格线，卖出一点"
        self._record(ts_ms, side, price, qty, reason, True)
        return True

    def apply_funding(self, rate, mark):
        """资金费: 做多且费率为正时付钱, 做空时收钱 (反之亦然)。"""
        pay = -self.s["pos_qty"] * mark * rate
        self.s["cash_flow"] += pay
        self.s["funding_total"] += pay
        return pay

    def process_candle(self, candle, trend_state):
        """candle = [ts_ms, open, high, low, close]。路径假设与回测一致。"""
        s = self.s
        if s["liquidated"]:
            return
        ts, o, h, l, c = candle
        path = [o, h, l, c] if c >= o else [o, l, h, c]
        for a, b in zip(path, path[1:]):
            if b > a:                   # 往上涨: 穿过上一格就卖
                while self.level(s["k"] + 1) <= b:
                    fill = self.level(s["k"] + 1) if a < self.level(s["k"] + 1) else a
                    self.trade(-1, fill, ts, trend_state)
                    s["k"] += 1
            elif b < a:                 # 往下跌: 穿过下一格就买
                while self.level(s["k"] - 1) >= b:
                    fill = self.level(s["k"] - 1) if a > self.level(s["k"] - 1) else a
                    self.trade(+1, fill, ts, trend_state)
                    s["k"] -= 1
            # 爆仓检查 (与回测一致: 权益 <= 仓位价值的 0.5%)
            if s["pos_qty"] != 0 and self.equity(b) <= 0.005 * abs(s["pos_qty"] * b):
                s["liquidated"] = True
                log("LIQUIDATED at", b, "equity", self.equity(b))
                return
        s["last_candle_ts"] = ts


# ---------------------------------------------------------------- 行情拉取
def fetch_candles(bar, limit=300):
    d = get_json(f"{OKX}/api/v5/market/candles?instId={INST}&bar={bar}&limit={limit}")
    rows = []
    for r in d.get("data", []):
        # r: [ts, o, h, l, c, vol, ..., confirm]  confirm=1 表示已收盘
        if len(r) > 8 and r[8] != "1":
            continue
        rows.append([int(r[0]), float(r[1]), float(r[2]), float(r[3]), float(r[4])])
    return sorted(rows)


def fetch_candles_since(since_ts):
    """拉 since_ts 之后所有已收盘 1 分钟 K 线 (含长时间停机后的回放)。"""
    recent = fetch_candles("1m", 300)
    if since_ts is None or (recent and recent[0][0] <= since_ts + 60_000):
        return [c for c in recent if since_ts is None or c[0] > since_ts]
    # 停机太久, 用历史接口往回翻页 (最多回放 7 天, 再久就跳过并记日志)
    floor = max(since_ts, int(time.time() * 1000) - 7 * 86400 * 1000)
    if floor > since_ts:
        log("gap too long, replaying only last 7 days")
    rows, after = [], int(time.time() * 1000)
    while True:
        d = get_json(f"{OKX}/api/v5/market/history-candles?instId={INST}"
                     f"&bar=1m&after={after}&limit=100")
        data = d.get("data", [])
        if not data:
            break
        for r in data:
            ts = int(r[0])
            if ts > floor:
                rows.append([ts, float(r[1]), float(r[2]), float(r[3]), float(r[4])])
        after = int(data[-1][0])
        if after <= floor:
            break
        time.sleep(0.12)
    return sorted({c[0]: c for c in rows}.values())


def fetch_funding_since(since_ts):
    """since_ts 之后已结算的资金费率 [(结算时间ms, 费率)]。"""
    d = get_json(f"{OKX}/api/v5/public/funding-rate-history?instId={INST}&limit=100")
    out = []
    for r in d.get("data", []):
        ts = int(r["fundingTime"])
        if ts > since_ts:
            out.append((ts, float(r["realizedRate"])))
    return sorted(out)


class TrendTracker:
    """用 4 小时 K 线算任意时点的 14 天涨跌幅。"""

    def __init__(self):
        self.ts_list = []
        self.closes = []

    def refresh(self):
        rows = fetch_candles("4H", 300)     # 300 根 4H = 50 天, 够算 14 天
        self.ts_list = [r[0] for r in rows]
        self.closes = [r[4] for r in rows]

    def ret14(self, ts_ms, price):
        target = ts_ms - TREND_DAYS * 86400 * 1000
        i = bisect.bisect_right(self.ts_list, target) - 1
        if i < 0:
            return None
        return price / self.closes[i] - 1

    def state(self, ts_ms, price):
        ret = self.ret14(ts_ms, price)
        if ret is None:
            return 0, None
        if ret < -TREND_THRESHOLD:
            return -1, ret
        if ret > TREND_THRESHOLD:
            return 1, ret
        return 0, ret


# ---------------------------------------------------------------- 状态存取
def load_state():
    try:
        with open(STATE_PATH) as f:
            return json.load(f)
    except Exception:
        return None


def save_state(state):
    d = os.path.dirname(os.path.abspath(STATE_PATH))
    os.makedirs(d, exist_ok=True)
    tmp = STATE_PATH + ".tmp"
    with open(tmp, "w") as f:
        json.dump(state, f, ensure_ascii=False, indent=1)
    os.replace(tmp, STATE_PATH)     # 原子写, 断电不损坏


# ---------------------------------------------------------------- 状态展示
def build_status(engine, sol_price, trend_state, ret14):
    s = engine.s
    eq = engine.equity(sol_price) if sol_price else None
    pos = s["pos_qty"]
    notional = abs(pos * sol_price) if sol_price else 0.0
    upnl = (pos * (sol_price - s["avg_entry"])
            if sol_price and s["avg_entry"] else 0.0)
    trend_name = {-1: "downtrend", 0: "range", 1: "uptrend"}[trend_state]
    if s["liquidated"]:
        plain = "已经爆仓，模拟结束。"
    elif trend_state < 0:
        plain = "最近跌得凶，刹车已踩下：只卖不买，等行情稳住。"
    elif trend_state > 0:
        plain = "最近涨得凶，刹车已踩下：只买不卖，等行情稳住。"
    elif pos > 0:
        plain = "正常摆摊中，手里持有多单，涨了卖、跌了买。"
    elif pos < 0:
        plain = "正常摆摊中，手里持有空单，跌了买回、涨了卖出。"
    else:
        plain = "正常摆摊中，暂时空仓，等价格走到网格线。"
    return {
        "running": True,
        "name": "网格加刹车 · SOL",
        "symbol": INST,
        "equity": round(eq, 2) if eq is not None else None,
        "return_pct": round((eq / START_EQUITY - 1) * 100, 2) if eq else None,
        "cash": round(START_EQUITY + s["cash_flow"], 2),
        "sol_price": sol_price,
        "anchor_price": s["anchor_price"],
        "grid_band": s["k"],
        "k": s["k"],
        "next_buy_price": round(engine.level(s["k"] - 1), 4),
        "next_sell_price": round(engine.level(s["k"] + 1), 4),
        "trend_state": trend_name,
        "trend_ret14_pct": round(ret14 * 100, 2) if ret14 is not None else None,
        "trend_paused": trend_state != 0,
        "plain_status": plain,
        "position": {
            "side": "long" if pos > 0 else ("short" if pos < 0 else "flat"),
            "side_cn": "做多" if pos > 0 else ("做空" if pos < 0 else "空仓"),
            "qty": round(pos, 6),
            "notional": round(notional, 2),
            "avg_entry": round(s["avg_entry"], 4) if s["avg_entry"] else None,
            "upnl": round(upnl, 2),
        },
        "trades": s["trades"],
        "recent_trades": list(reversed(s["recent_trades"][-20:])),
        "blocked_cap": s["blocked_cap"],
        "blocked_trend": s["blocked_trend"],
        "fees_total": round(s["fees_total"], 2),
        "funding_total": round(s["funding_total"], 2),
        "liquidated": s["liquidated"],
        "started_at": s["started_at"],
        "last_cycle_at": STATUS.get("last_cycle_at"),
        "last_candle_ts": s["last_candle_ts"],
        "error": STATUS.get("error"),
        "params": {
            "start_equity": START_EQUITY, "grid_value": GRID_VALUE,
            "spacing_pct": SPACING * 100, "cap_notional": CAP_NOTIONAL,
            "trend_days": TREND_DAYS, "trend_threshold_pct": TREND_THRESHOLD * 100,
            "fee_pct": FEE_RATE * 100,
        },
    }


def status_server():
    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path.rstrip("/") in ("", "/health", "/status"):
                body = json.dumps(STATUS, ensure_ascii=False).encode()
                self.send_response(200)
            else:
                body = b'{"error":"not found"}'
                self.send_response(404)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    port = int(os.environ.get("PORT", "8080"))
    ThreadingHTTPServer(("0.0.0.0", port), H).serve_forever()


# ---------------------------------------------------------------- 主循环
def main():
    threading.Thread(target=status_server, daemon=True).start()
    trend = TrendTracker()
    state = load_state()
    engine = None
    if state:
        engine = GridEngine(state)
        log("resumed state, anchor", state["anchor_price"],
            "k", state["k"], "pos", state["pos_qty"],
            "last_candle_ts", state["last_candle_ts"])
    while True:
        try:
            trend.refresh()
            now_ms = int(time.time() * 1000)
            if engine is None:
                # 首次启动: 锚点 = 当时 SOL 价格
                rows = fetch_candles("1m", 5)
                if not rows:
                    raise RuntimeError("no SOL candles from OKX")
                anchor = rows[-1][4]
                engine = GridEngine.fresh(anchor, now_ms)
                engine.s["last_candle_ts"] = rows[-1][0]
                save_state(engine.s)
                log("fresh start, anchor SOL =", anchor)
            candles = fetch_candles_since(engine.s["last_candle_ts"])
            funding = fetch_funding_since(engine.s["last_funding_ts"])
            fi = 0
            for candle in candles:
                # 资金费结算时点在 K 线之前就先计入 (用该 K 线开盘价估算)
                while fi < len(funding) and funding[fi][0] <= candle[0]:
                    engine.apply_funding(funding[fi][1], candle[1])
                    engine.s["last_funding_ts"] = funding[fi][0]
                    fi += 1
                t_state, _ = trend.state(candle[0], candle[1])
                engine.process_candle(candle, t_state)
            # 没有新 K 线时到期的资金费也计入
            sol_price = candles[-1][4] if candles else STATUS.get("sol_price")
            if sol_price is None:
                rows = fetch_candles("1m", 5)
                sol_price = rows[-1][4] if rows else None
            while fi < len(funding) and funding[fi][0] <= now_ms:
                if sol_price:
                    engine.apply_funding(funding[fi][1], sol_price)
                engine.s["last_funding_ts"] = funding[fi][0]
                fi += 1
            save_state(engine.s)
            t_state, ret14 = trend.state(now_ms, sol_price) if sol_price else (0, None)
            STATUS.update(build_status(engine, sol_price, t_state, ret14))
            STATUS["last_cycle_at"] = datetime.now(timezone.utc).isoformat()
            STATUS["error"] = None
            log("SOL", sol_price, "equity", STATUS["equity"], "k", engine.s["k"],
                "pos", round(engine.s["pos_qty"], 4), "trend", STATUS["trend_state"],
                "ret14%", STATUS["trend_ret14_pct"], "trades", engine.s["trades"],
                "blocked cap/trend", engine.s["blocked_cap"], engine.s["blocked_trend"])
        except Exception as e:
            STATUS["error"] = repr(e)
            log("error", repr(e))
        time.sleep(POLL_SECONDS)


# ---------------------------------------------------------------- 自测
def selftest():
    """合成价格验证: 网格触发方向、趋势刹车、仓位上限都不能写反。
    价格用很多小步走, 避免单根 K 线路径假设造成的来回穿越。"""
    ts_counter = [0]

    def move(e, start, end, trend_state, steps=50):
        for i in range(steps):
            a = start + (end - start) * i / steps
            b = start + (end - start) * (i + 1) / steps
            ts_counter[0] += 60_000
            e.process_candle([ts_counter[0], a, max(a, b), min(a, b), b],
                             trend_state)
        return end

    # 1) 震荡: 跌 1% 买, 涨回卖, 应赚钱 (扣费后仍为正)
    e = GridEngine.fresh(100.0, 0)
    price = 100.0
    for _ in range(10):
        price = move(e, price, price * 0.99, 0)
        price = move(e, price, price / 0.99, 0)
    assert e.s["trades"] == 20, e.s["trades"]
    assert e.equity(price) > START_EQUITY, e.equity(price)
    print("selftest 震荡赚钱 OK, equity", round(e.equity(price), 2))

    # 2) 下跌趋势刹车: 跌穿网格线不许买; 反弹卖出放行 (顺势建空)
    e = GridEngine.fresh(100.0, 0)
    move(e, 100.0, 95.0, -1)
    assert e.s["pos_qty"] == 0 and e.s["blocked_trend"] >= 5, e.s
    move(e, 95.0, 97.0, -1)
    assert e.s["pos_qty"] < 0, e.s["pos_qty"]
    print("selftest 下跌刹车 OK, blocked", e.s["blocked_trend"],
          "反弹建空 qty", round(e.s["pos_qty"], 3))

    # 3) 上涨趋势刹车: 涨穿网格线不许卖
    e = GridEngine.fresh(100.0, 0)
    move(e, 100.0, 106.0, 1)
    assert e.s["pos_qty"] == 0 and e.s["blocked_trend"] >= 5, e.s
    print("selftest 上涨刹车 OK, blocked", e.s["blocked_trend"])

    # 4) 仓位上限: 一直跌一直买, 仓位名义价值不能超过上限太多
    e = GridEngine.fresh(100.0, 0)
    price = 100.0
    for _ in range(60):
        price = move(e, price, price * 0.99, 0, steps=10)
        assert abs(e.s["pos_qty"] * price) <= CAP_NOTIONAL + GRID_VALUE
    assert e.s["blocked_cap"] > 0
    print("selftest 仓位上限 OK, blocked_cap", e.s["blocked_cap"],
          "notional", round(abs(e.s["pos_qty"] * price), 1))
    print("ALL SELFTESTS PASSED")


if __name__ == "__main__":
    if "--selftest" in sys.argv:
        selftest()
    else:
        main()
