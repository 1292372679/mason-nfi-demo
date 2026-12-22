#!/usr/bin/env python3
"""结构化多空 Alpha · 模拟盘 (paper trading only).

黑盒复刻自公开前端页面展示的设计 (非原作者源码):
  引擎 A: 做多 HYPE。EMA30 日线锚价, 迟滞死区 ±5% 才调仓,
          动态杠杆 base 0.9 / min 0.4 / max 1.4 / slope 2.5, 越跌越加。
  引擎 B: 做空 30 个高 FDV 山寨, 总目标杠杆 0.75x, 单币上限 3% 净值,
          涨到 1.5 倍目标名义削峰, 跌 -50/-60/-70% 阶梯止盈,
          跌 >=50% 且资金费年化 <=-80% 退出归档。
  风控:   双边总杠杆上限 2.5x; 回撤 30% 暂停引擎 A 抄底加仓, 20% 恢复。

安全边界: 纯模拟。只读 OKX 公开行情, 无任何密钥, 绝不下真实订单。
手续费按 Maker 0.02%/笔模拟; 资金费在 OKX 结算时按 settFundingRate 计入。
状态存 /data/state.json (Railway Volume), 无 /data 时存本地 state.json。
"""
import json
import os
import threading
import time
import urllib.request
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# ---- 参数 (均衡档, 来自公开前端展示) ----
START_EQUITY = 2000.0
ENGINE_A_COIN = "HYPE"
DEADBAND = 0.05
BASE_LEV, MIN_LEV, MAX_LEV, SLOPE = 0.9, 0.4, 1.4, 2.5
ENGINE_B_LEV = 0.75
MAX_SINGLE_SHORT_PCT = 0.03
CAP_TRIM_MULT = 1.5
TP_STEPS = [-0.50, -0.60, -0.70]      # 每档平掉初始仓的 1/3, 最后一档清仓归档
NEG_FUND_DROP = -0.50
NEG_FUND_APR_LIMIT = -80.0            # 年化 %
MAX_GROSS_LEV = 2.5
DD_PAUSE, DD_RESUME = 0.30, 0.20
REFILL_DAYS = float(os.environ.get("REFILL_DAYS", "0"))  # 0=不自动补齐 (原设计)
FEE_RATE = 0.0002                     # Maker 0.02%
POLL_SECONDS = int(os.environ.get("POLL_SECONDS", "60"))
FUNDING_POLL_SECONDS = 900
PORT = int(os.environ.get("PORT", "8080"))
STATE_PATH = os.environ.get("STATE_PATH") or (
    "/data/state.json" if os.path.isdir("/data") else "state.json")
OKX = "https://www.okx.com"

BASKET = ("ARB OP STRK ZK APT SEI TIA SUI ENA W EIGEN PYTH FIL ICP ADA DOT "
          "NEAR ATOM INJ LDO IMX BLUR ARKM DYDX GMX APE ENS SAND MANA AXS").split()
assert len(BASKET) == 30, len(BASKET)

STATUS = {"running": True, "error": None, "last_cycle_at": None}


def log(*a):
    print(datetime.now(timezone.utc).isoformat(), *a, flush=True)


def iso(ts_ms):
    return datetime.fromtimestamp(ts_ms / 1000, timezone.utc).isoformat()


def get_json(url):
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.loads(r.read())


def inst(coin):
    return f"{coin}-USDT-SWAP"


# ---------------------------------------------------------------- 引擎
class AlphaEngine:
    """纯逻辑 + 状态 dict (可 JSON 序列化)。prices: {coin: price}"""

    def __init__(self, state):
        self.s = state

    @classmethod
    def fresh(cls, now_ms):
        return cls({
            "cash_flow": 0.0, "fees_total": 0.0, "funding_total": 0.0,
            "peak_equity": START_EQUITY, "dip_paused": False,
            "hy_anchor": None, "hy_dir": None, "p_ref": None,
            "positions": {},          # coin -> leg dict (含已归档)
            "recent_trades": [], "trades": 0,
            "last_funding_applied": {},   # coin -> prevFundingTime ms
            "funding_rates": {},          # coin -> {rate, apr, ts}
            "last_refill_ts": None,
            "started_at": iso(now_ms), "liquidated": False,
        })

    # ---- 账本 ----
    def equity(self, prices):
        total = START_EQUITY + self.s["cash_flow"]
        for coin, leg in self.s["positions"].items():
            if leg["qty"] and coin in prices:
                total += leg["qty"] * prices[coin]
        return total

    def _leg(self, coin, engine):
        return self.s["positions"].setdefault(coin, {
            "coin": coin, "engine": engine, "qty": 0.0, "avg_entry": None,
            "init_qty": 0.0, "target_notional": 0.0, "realized": 0.0,
            "fees": 0.0, "funding": 0.0, "tp_steps_done": 0,
            "cap_trim_cnt": 0, "retired": False, "retire_reason": None,
        })

    def trade(self, coin, engine, qty_delta, price, reason, now_ms):
        """qty_delta 带符号: 正=买入/加多或平空, 负=卖出。"""
        if abs(qty_delta * price) < 1.0:
            return
        leg = self._leg(coin, engine)
        fee = abs(qty_delta * price) * FEE_RATE
        # 已实现盈亏: 减仓部分按均价结算
        if leg["qty"] and (leg["qty"] > 0) != (qty_delta > 0):
            closed = min(abs(qty_delta), abs(leg["qty"]))
            sign = 1 if leg["qty"] > 0 else -1
            leg["realized"] += sign * (price - leg["avg_entry"]) * closed
        # 更新均价 (加仓方向)
        new_qty = leg["qty"] + qty_delta
        if leg["qty"] == 0 or (leg["qty"] > 0) == (qty_delta > 0):
            total_cost = abs(leg["qty"]) * (leg["avg_entry"] or price) \
                + abs(qty_delta) * price
            leg["avg_entry"] = total_cost / abs(new_qty) if new_qty else None
        elif new_qty == 0:
            leg["avg_entry"] = None
        leg["qty"] = new_qty
        leg["fees"] += fee
        self.s["cash_flow"] -= qty_delta * price + fee
        self.s["fees_total"] += fee
        self.s["trades"] += 1
        self.s["recent_trades"].append({
            "time": iso(now_ms), "coin": coin, "engine": engine,
            "side": "buy" if qty_delta > 0 else "sell",
            "price": price, "qty": round(abs(qty_delta), 6),
            "value_usdt": round(abs(qty_delta * price), 2),
            "fee": round(fee, 4), "reason": reason,
        })
        self.s["recent_trades"] = self.s["recent_trades"][-100:]
        log(f"TRADE {engine} {coin} {'buy' if qty_delta>0 else 'sell'} "
            f"{abs(qty_delta*price):.2f}U @ {price} ({reason})")

    def apply_funding(self, coin, price, rate):
        leg = self.s["positions"].get(coin)
        if not leg or not leg["qty"]:
            return
        # 多头付正费率, 空头收; cash 变化 = -qty*price*rate
        amt = -leg["qty"] * price * rate
        leg["funding"] += amt
        self.s["cash_flow"] += amt
        self.s["funding_total"] += amt

    # ---- 主逻辑一轮 ----
    def cycle(self, prices, p_ref, now_ms):
        s = self.s
        eq = self.equity(prices)
        if eq <= 0:
            s["liquidated"] = True
            return
        s["peak_equity"] = max(s["peak_equity"], eq)
        dd = 1 - eq / s["peak_equity"] if s["peak_equity"] else 0
        if dd >= DD_PAUSE:
            s["dip_paused"] = True
        elif dd <= DD_RESUME:
            s["dip_paused"] = False
        s["p_ref"] = p_ref

        self._engine_b(prices, eq, now_ms)
        self._engine_a(prices, p_ref, eq, now_ms)

    def _engine_b(self, prices, eq, now_ms):
        s = self.s
        per_leg_target = min(eq * ENGINE_B_LEV / len(BASKET),
                             eq * MAX_SINGLE_SHORT_PCT)
        for coin in BASKET:
            price = prices.get(coin)
            if not price:
                continue
            leg = self._leg(coin, "B")
            if leg["retired"]:
                continue
            if leg["qty"] == 0 and leg["init_qty"] == 0:
                # 首次建仓
                leg["target_notional"] = per_leg_target
                qty = -per_leg_target / price
                leg["init_qty"] = qty
                self.trade(coin, "B", qty, price, "空篮建仓", now_ms)
                continue
            if leg["qty"] >= 0:
                continue
            drop = price / leg["avg_entry"] - 1 if leg["avg_entry"] else 0
            notional = abs(leg["qty"] * price)
            # 负费率哨兵: 跌够了且资金费年化太负 -> 退出归档
            apr = s["funding_rates"].get(coin, {}).get("apr")
            if drop <= NEG_FUND_DROP and apr is not None and apr <= NEG_FUND_APR_LIMIT:
                self.trade(coin, "B", -leg["qty"], price,
                           f"负费率哨兵退出 (跌{drop:.0%}, 费率年化{apr:.0f}%)", now_ms)
                leg["retired"], leg["retire_reason"] = True, "retired_fund"
                continue
            # 阶梯止盈
            while leg["tp_steps_done"] < len(TP_STEPS) \
                    and drop <= TP_STEPS[leg["tp_steps_done"]]:
                step = leg["tp_steps_done"]
                if step == len(TP_STEPS) - 1:
                    self.trade(coin, "B", -leg["qty"], price,
                               f"阶梯止盈{TP_STEPS[step]:.0%} 清仓归档", now_ms)
                    leg["retired"], leg["retire_reason"] = True, "retired_tp"
                else:
                    close_qty = abs(leg["init_qty"]) / len(TP_STEPS)
                    close_qty = min(close_qty, abs(leg["qty"]))
                    self.trade(coin, "B", close_qty, price,
                               f"阶梯止盈{TP_STEPS[step]:.0%}", now_ms)
                leg["tp_steps_done"] += 1
                if leg["retired"] or leg["qty"] >= 0:
                    break
            if leg["retired"] or leg["qty"] >= 0:
                continue
            # 暴涨削峰: 名义涨到 1.5 倍目标 -> 压回目标
            notional = abs(leg["qty"] * price)
            if leg["target_notional"] and notional >= CAP_TRIM_MULT * leg["target_notional"]:
                excess = (notional - leg["target_notional"]) / price
                self.trade(coin, "B", excess, price,
                           f"暴涨削峰 (名义{notional:.0f}U>1.5x目标)", now_ms)
                leg["cap_trim_cnt"] += 1
                continue
            # 自动补齐 (默认关): 跌幅<65% 的活跃腿补回目标
            if REFILL_DAYS > 0 and drop > -0.65 \
                    and notional < 0.8 * leg["target_notional"]:
                last = s["last_refill_ts"] or 0
                if now_ms - last >= REFILL_DAYS * 86400_000:
                    add = (leg["target_notional"] - notional) / price
                    self.trade(coin, "B", -add, price, "空篮补齐", now_ms)
                    s["last_refill_ts"] = now_ms

    def _engine_a(self, prices, p_ref, eq, now_ms):
        s = self.s
        price = prices.get(ENGINE_A_COIN)
        if not price or not p_ref:
            return
        leg = self._leg(ENGINE_A_COIN, "A")
        deviation = price / p_ref - 1
        target_lev = max(MIN_LEV, min(MAX_LEV, BASE_LEV - SLOPE * deviation))
        active_b = sum(1 for c in BASKET
                       if not s["positions"].get(c, {}).get("retired")
                       and s["positions"].get(c, {}).get("qty", 0) < 0)
        basket_scale = active_b / len(BASKET)
        target_notional = eq * target_lev * basket_scale
        # 双边总杠杆上限
        b_notional = sum(abs(s["positions"][c]["qty"] * prices[c])
                         for c in BASKET
                         if c in prices and s["positions"].get(c, {}).get("qty"))
        max_a = max(0.0, MAX_GROSS_LEV * eq - b_notional)
        target_notional = min(target_notional, max_a)
        # 回撤熔断: 暂停抄底加仓 (只许减)
        current_notional = leg["qty"] * price
        if s["dip_paused"] and target_notional > current_notional:
            target_notional = current_notional
        s["target_lev_a"] = round(target_lev, 4)
        s["basket_scale"] = round(basket_scale, 4)
        # 迟滞死区: 首次建仓或价格穿出 ±5% 才调仓
        if s["hy_anchor"] is None:
            trigger, reason = True, "引擎A首次建仓"
        elif price >= s["hy_anchor"] * (1 + DEADBAND):
            trigger, reason = True, f"穿出死区上方 (偏离锚价{deviation:+.1%}) 减仓调杠杆"
            s["hy_dir"] = "sell"
        elif price <= s["hy_anchor"] * (1 - DEADBAND):
            trigger, reason = True, f"穿出死区下方 (偏离锚价{deviation:+.1%}) 加仓抄底"
            s["hy_dir"] = "buy"
        else:
            trigger = False
        if not trigger:
            return
        s["hy_anchor"] = price
        if s["hy_dir"] is None:
            s["hy_dir"] = "buy" if deviation < 0 else "sell"
        target_qty = target_notional / price
        self.trade(ENGINE_A_COIN, "A", target_qty - leg["qty"], price,
                   f"{reason}, 目标杠杆{target_lev:.2f}x", now_ms)

    # ---- 状态输出 ----
    def status(self, prices):
        s = self.s
        eq = self.equity(prices)
        legs, a_notional, b_notional = [], 0.0, 0.0
        for coin, leg in sorted(s["positions"].items()):
            price = prices.get(coin)
            notional = leg["qty"] * price if price else 0.0
            if leg["engine"] == "A":
                a_notional += abs(notional)
            else:
                b_notional += abs(notional)
            unreal = (leg["qty"] * (price - leg["avg_entry"])
                      if price and leg["avg_entry"] else 0.0)
            legs.append({
                "coin": coin, "engine": leg["engine"], "qty": round(leg["qty"], 6),
                "avg_entry": leg["avg_entry"], "price": price,
                "notional": round(notional, 2),
                "drop_pct": (round(price / leg["avg_entry"] - 1, 4)
                             if price and leg["avg_entry"] else None),
                "unrealized": round(unreal, 2),
                "realized": round(leg["realized"], 2),
                "funding": round(leg["funding"], 2),
                "fees": round(leg["fees"], 2),
                "target_notional": round(leg["target_notional"], 2),
                "tp_steps_done": leg["tp_steps_done"],
                "cap_trim_cnt": leg["cap_trim_cnt"],
                "retired": leg["retired"], "retire_reason": leg["retire_reason"],
                "funding_apr": s["funding_rates"].get(coin, {}).get("apr"),
            })
        gross = (a_notional + b_notional) / eq if eq else 0
        net = (a_notional - b_notional) / eq if eq else 0
        return {
            "running": STATUS["running"], "error": STATUS["error"],
            "strategy": "结构化多空 Alpha (模拟复刻)",
            "started_at": s["started_at"], "last_cycle_at": STATUS["last_cycle_at"],
            "equity": round(eq, 2), "start_equity": START_EQUITY,
            "pnl": round(eq - START_EQUITY, 2),
            "pnl_pct": round((eq / START_EQUITY - 1) * 100, 2),
            "peak_equity": round(s["peak_equity"], 2),
            "drawdown_pct": round((1 - eq / s["peak_equity"]) * 100, 2)
            if s["peak_equity"] else 0,
            "dip_paused": s["dip_paused"], "liquidated": s["liquidated"],
            "engine_a": {
                "coin": ENGINE_A_COIN, "price": prices.get(ENGINE_A_COIN),
                "p_ref_ema30": s["p_ref"], "hy_anchor": s["hy_anchor"],
                "hy_dir": s["hy_dir"], "deadband_pct": DEADBAND * 100,
                "target_lev": s.get("target_lev_a"),
                "actual_lev": round(a_notional / eq, 4) if eq else 0,
                "basket_scale": s.get("basket_scale"),
            },
            "engine_b": {
                "target_lev": ENGINE_B_LEV,
                "actual_lev": round(b_notional / eq, 4) if eq else 0,
                "active_legs": sum(1 for l in legs
                                   if l["engine"] == "B" and not l["retired"]
                                   and l["qty"] < 0),
                "retired_legs": sum(1 for l in legs if l["retired"]),
            },
            "gross_lev": round(gross, 4), "net_lev": round(net, 4),
            "max_gross_lev": MAX_GROSS_LEV,
            "fees_total": round(s["fees_total"], 2),
            "funding_total": round(s["funding_total"], 2),
            "trades": s["trades"],
            "positions": [l for l in legs if l["qty"] != 0],
            "retired": [l for l in legs if l["retired"]],
            "recent_trades": s["recent_trades"][-20:],
        }


# ---------------------------------------------------------------- 行情
def fetch_prices():
    data = get_json(f"{OKX}/api/v5/market/tickers?instType=SWAP")
    prices = {}
    wanted = {inst(c): c for c in [ENGINE_A_COIN] + BASKET}
    for row in data.get("data", []):
        coin = wanted.get(row["instId"])
        if coin and row.get("last"):
            prices[coin] = float(row["last"])
    return prices


def fetch_ema30():
    data = get_json(f"{OKX}/api/v5/market/candles?instId={inst(ENGINE_A_COIN)}"
                    f"&bar=1D&limit=60")
    rows = data.get("data", [])
    closes = [float(r[4]) for r in reversed(rows) if r[8] == "1"]  # 已确认K线
    if len(closes) < 30:
        closes = [float(r[4]) for r in reversed(rows)]
    if not closes:
        return None
    k = 2 / (30 + 1)
    ema = closes[0]
    for c in closes[1:]:
        ema = c * k + ema * (1 - k)
    return ema


def fetch_funding(engine, prices):
    """更新资金费率 + 结算时计入。首次只记基准, 不追溯。"""
    for coin in [ENGINE_A_COIN] + BASKET:
        try:
            data = get_json(f"{OKX}/api/v5/public/funding-rate?instId={inst(coin)}")
            row = data["data"][0]
            rate = float(row["fundingRate"])
            engine.s["funding_rates"][coin] = {
                "rate": rate, "apr": round(rate * 3 * 365 * 100, 2),
                "ts": int(row["ts"]),
            }
            prev_ts = int(row["prevFundingTime"])
            applied = engine.s["last_funding_applied"].get(coin)
            if applied is None:
                engine.s["last_funding_applied"][coin] = prev_ts
            elif prev_ts > applied and coin in prices:
                sett = float(row.get("settFundingRate") or rate)
                engine.apply_funding(coin, prices[coin], sett)
                engine.s["last_funding_applied"][coin] = prev_ts
                log(f"FUNDING {coin} rate={sett:.6f}")
        except Exception as e:
            log("funding fetch fail", coin, e)


# ---------------------------------------------------------------- 主程序
def load_state(now_ms):
    if os.path.exists(STATE_PATH):
        try:
            with open(STATE_PATH) as f:
                return AlphaEngine(json.load(f))
        except Exception as e:
            log("state load fail, fresh start:", e)
    return AlphaEngine.fresh(now_ms)


def save_state(engine):
    tmp = STATE_PATH + ".tmp"
    os.makedirs(os.path.dirname(STATE_PATH) or ".", exist_ok=True)
    with open(tmp, "w") as f:
        json.dump(engine.s, f)
    os.replace(tmp, STATE_PATH)


ENGINE = None
PRICES = {}


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path.startswith("/health"):
            body, code = b'{"ok":true}', 200
        elif self.path.startswith("/status"):
            try:
                body = json.dumps(ENGINE.status(PRICES),
                                  ensure_ascii=False).encode()
                code = 200
            except Exception as e:
                body, code = json.dumps({"error": str(e)}).encode(), 500
        else:
            body, code = b'{"service":"alpha-trader","endpoints":["/status","/health"]}', 200
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


def main():
    global ENGINE, PRICES
    now_ms = int(time.time() * 1000)
    ENGINE = load_state(now_ms)
    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    log(f"alpha-trader up on :{PORT}, state={STATE_PATH}, "
        f"positions={len(ENGINE.s['positions'])}")
    last_funding = 0
    while True:
        try:
            PRICES = fetch_prices()
            missing = [c for c in [ENGINE_A_COIN] + BASKET if c not in PRICES]
            if missing:
                log("missing prices:", missing)
            if time.time() - last_funding >= FUNDING_POLL_SECONDS:
                fetch_funding(ENGINE, PRICES)
                last_funding = time.time()
            p_ref = fetch_ema30()
            ENGINE.cycle(PRICES, p_ref, int(time.time() * 1000))
            save_state(ENGINE)
            STATUS["error"] = None
            STATUS["last_cycle_at"] = datetime.now(timezone.utc).isoformat()
            st = ENGINE.status(PRICES)
            log(f"cycle equity={st['equity']} gross={st['gross_lev']}x "
                f"net={st['net_lev']}x A={st['engine_a']['actual_lev']}x "
                f"B={st['engine_b']['actual_lev']}x legs={st['engine_b']['active_legs']}")
            if ENGINE.s["liquidated"]:
                log("LIQUIDATED, stopping cycles")
                STATUS["running"] = False
                break
        except Exception as e:
            STATUS["error"] = str(e)
            log("cycle error:", e)
        time.sleep(POLL_SECONDS)


if __name__ == "__main__":
    main()
