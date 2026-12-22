"""ETHUSDT Grid Engine V2.0 — LOCAL PAPER + BINANCE LIVE MARKET DATA.

MODE: LOCAL PAPER
MARKET DATA: BINANCE LIVE
TRADING EXECUTION: LOCAL SIMULATION
BINANCE API KEY: NOT REQUIRED
REAL ORDERS: DISABLED

Market data only: Binance USDT-M public WebSocket (aggTrade + depth5 +
markPrice) with REST polling fallback. No order/cancel/account requests
are ever sent to Binance. All fills are PAPER SIMULATED by the local
V2.0 engine (engine.py, algorithm and parameters unchanged).
Deployment initialization only: capital = engine default 1000 USDT,
p0 = ETH live price at first start, persisted afterwards.
"""
import base64, hashlib, json, os, socket, ssl, struct, threading, time
import urllib.request
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from engine import ArithmeticGridEngineV2

STATE_PATH = os.environ.get("STATE_PATH", "/data/state.json")
META_PATH = os.environ.get("META_PATH", "/data/meta.json")
DAILY_DIR = os.environ.get("DAILY_DIR", "/data")
PORT = int(os.environ.get("PORT", "8080"))
STALE_SEC = float(os.environ.get("STALE_SEC", "10"))
WS_HOST = "fstream.binance.com"
# Binance USD-M WS is routed since 2026-04-23: legacy /stream only pushes
# /public streams (depth), aggTrade/markPrice silently never arrive there.
# Market streams must go via /market, depth via /public (two connections).
WS_MARKET_PATH = "/market/stream?streams=ethusdt@aggTrade/ethusdt@markPrice@1s"
WS_PUBLIC_PATH = "/public/stream?streams=ethusdt@depth5@100ms"
REST_PRICE = "https://fapi.binance.com/fapi/v1/ticker/price?symbol=ETHUSDT"
REST_PREMIUM = "https://fapi.binance.com/fapi/v1/premiumIndex?symbol=ETHUSDT"
REST_DEPTH = "https://fapi.binance.com/fapi/v1/depth?symbol=ETHUSDT&limit=5"

BANNER = [
    "MODE: LOCAL PAPER",
    "MARKET DATA: BINANCE LIVE",
    "TRADING EXECUTION: LOCAL SIMULATION",
    "BINANCE API KEY: NOT REQUIRED",
    "REAL ORDERS: DISABLED",
]

lock = threading.Lock()
engine = None
meta = {"last_applied_funding_time": None, "pending_funding": None}
market = {
    "price": None, "mark_price": None, "best_bid": None, "best_ask": None,
    "funding_rate": None, "next_funding_time": None,
    "last_tick_at": None, "source": None, "ws_connected": False,
    "ws_public_connected": False,
    "ticks": 0, "error": None,
}
runtime = {"running": False, "started_at": None, "last_cycle_at": None,
           "cycles": 0, "stale_paused": False}


def now_iso():
    return datetime.now(timezone.utc).isoformat()


def fetch_json(url, timeout=10):
    req = urllib.request.Request(url, headers={"User-Agent": "eth-grid-paper/2.0"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode())


# ---------- Binance public market data (no keys, read-only) ----------
def rest_price():
    return float(fetch_json(REST_PRICE)["price"])


def rest_premium():
    d = fetch_json(REST_PREMIUM)
    return float(d["markPrice"]), float(d["lastFundingRate"]), int(d["nextFundingTime"])


def rest_depth():
    d = fetch_json(REST_DEPTH)
    return float(d["bids"][0][0]), float(d["asks"][0][0])


class WSClient:
    """Minimal RFC6455 client (stdlib only) for Binance public streams."""

    def __init__(self, host, path):
        self.host, self.path = host, path
        self.sock = None
        self.buf = b""

    def connect(self):
        raw = socket.create_connection((self.host, 443), timeout=15)
        self.sock = ssl.create_default_context().wrap_socket(raw, server_hostname=self.host)
        key = base64.b64encode(os.urandom(16)).decode()
        self.sock.sendall((
            f"GET {self.path} HTTP/1.1\r\nHost: {self.host}\r\n"
            "Upgrade: websocket\r\nConnection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n").encode())
        resp = b""
        while b"\r\n\r\n" not in resp:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise ConnectionError("WS handshake closed")
            resp += chunk
        head, self.buf = resp.split(b"\r\n\r\n", 1)
        if b" 101" not in head.split(b"\r\n")[0]:
            raise ConnectionError(f"WS handshake failed: {head[:200]!r}")
        self.sock.settimeout(30)

    def _read_exact(self, n):
        while len(self.buf) < n:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise ConnectionError("WS closed")
            self.buf += chunk
        out, self.buf = self.buf[:n], self.buf[n:]
        return out

    def _send_frame(self, opcode, payload=b""):
        mask = os.urandom(4)
        header = bytes([0x80 | opcode])
        ln = len(payload)
        if ln < 126:
            header += bytes([0x80 | ln])
        elif ln < 65536:
            header += bytes([0x80 | 126]) + struct.pack(">H", ln)
        else:
            header += bytes([0x80 | 127]) + struct.pack(">Q", ln)
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        self.sock.sendall(header + mask + masked)

    def recv_message(self):
        payload = b""
        while True:
            b1, b2 = self._read_exact(2)
            fin, opcode = b1 & 0x80, b1 & 0x0F
            ln = b2 & 0x7F
            if ln == 126:
                ln = struct.unpack(">H", self._read_exact(2))[0]
            elif ln == 127:
                ln = struct.unpack(">Q", self._read_exact(8))[0]
            data = self._read_exact(ln) if ln else b""
            if opcode == 0x9:      # ping -> pong
                self._send_frame(0xA, data)
                continue
            if opcode == 0x8:
                raise ConnectionError("WS close frame")
            payload += data
            if fin:
                return payload.decode("utf-8", "replace")

    def close(self):
        try:
            if self.sock:
                self.sock.close()
        except Exception:
            pass


_last_save_at = 0.0


def on_tick(price, source):
    global _last_save_at
    with lock:
        market.update(price=price, last_tick_at=time.time(), source=source)
        market["ticks"] += 1
        if engine is not None:
            engine.mark_day(datetime.now(timezone.utc).strftime("%Y-%m-%d"))
            before = len(engine.events)
            engine.process_price(price)
            filled = False
            for ev in engine.events[before:]:
                if ev["event"] in ("ENTRY_FILL", "EXIT_FILL"):
                    filled = True
                    print(f"[fill] PAPER SIMULATED {ev['event']} {ev.get('side')} "
                          f"qty={ev.get('quantity')} price={ev.get('price', ev.get('exit'))}",
                          flush=True)
            # Stale market: pause new opening orders.
            if not runtime["stale_paused"]:
                engine.generate_window(price)
            # aggTrade ticks arrive many times/sec; persist on fills and at
            # most every 5s otherwise (state write per tick saturates I/O).
            if filled or time.time() - _last_save_at >= 5:
                save_all()
                _last_save_at = time.time()
        runtime.update(last_cycle_at=now_iso())
        runtime["cycles"] += 1


def ws_loop(path, label, conn_key):
    backoff = 2
    while True:
        ws = WSClient(WS_HOST, path)
        try:
            ws.connect()
            market[conn_key] = True
            market["error"] = None
            backoff = 2
            print(f"[market] Binance WS {label} connected ({path})", flush=True)
            while True:
                msg = json.loads(ws.recv_message())
                stream, data = msg.get("stream", ""), msg.get("data", {})
                if "aggTrade" in stream:
                    on_tick(float(data["p"]), "binance_ws_aggTrade")
                elif "depth" in stream:
                    with lock:
                        if data.get("b"): market["best_bid"] = float(data["b"][0][0])
                        if data.get("a"): market["best_ask"] = float(data["a"][0][0])
                elif "markPrice" in stream:
                    with lock:
                        market["mark_price"] = float(data["p"])
                        market["funding_rate"] = float(data["r"])
                        market["next_funding_time"] = int(data["T"])
        except Exception as e:
            market[conn_key] = False
            market["error"] = f"WS {label} {type(e).__name__}: {e}"
            print(f"[market] WS {label} disconnected: {e}; reconnect in {backoff}s "
                  f"(REST fallback active)", flush=True)
            ws.close()
            time.sleep(backoff)
            backoff = min(60, backoff * 2)


def rest_loop():
    """REST fallback polling + funding settlement tracking."""
    while True:
        try:
            mark, rate, next_ft = rest_premium()
            with lock:
                market.update(mark_price=mark, funding_rate=rate,
                              next_funding_time=next_ft)
                pend = meta.get("pending_funding")
                now_ms = int(time.time() * 1000)
                if engine is not None and pend and now_ms >= pend["funding_time"] \
                        and meta.get("last_applied_funding_time") != pend["funding_time"]:
                    engine.apply_funding(pend["rate"], mark_price=mark,
                                         timestamp=pend["funding_time"])
                    meta["last_applied_funding_time"] = pend["funding_time"]
                    print(f"[funding] PAPER SIMULATED settlement rate={pend['rate']}",
                          flush=True)
                    save_all()
                meta["pending_funding"] = {"rate": rate, "funding_time": next_ft}
            # Fallback by tick age, not the ws_connected flag: a connected
            # socket can still be silent (e.g. wrong WS route), and that
            # must not block REST ticks and trip the stale pause.
            last = market["last_tick_at"]
            if last is None or time.time() - last > 5:
                price = rest_price()
                bid, ask = rest_depth()
                with lock:
                    market.update(best_bid=bid, best_ask=ask)
                on_tick(price, "binance_rest_fallback")
        except Exception as e:
            market["error"] = f"REST {type(e).__name__}: {e}"
            print(f"[market] REST error: {e}", flush=True)
        time.sleep(3)


def watchdog_loop():
    """Stale-market pause + per-minute status + daily report."""
    last_minute = 0
    while True:
        time.sleep(1)
        last = market["last_tick_at"]
        stale = last is None or (time.time() - last) > STALE_SEC
        if stale and not runtime["stale_paused"]:
            runtime["stale_paused"] = True
            print(f"[risk] market data stale >{STALE_SEC}s, pausing new orders",
                  flush=True)
        elif not stale and runtime["stale_paused"]:
            runtime["stale_paused"] = False
            print("[risk] market data fresh again, resuming new orders", flush=True)
        if time.time() - last_minute >= 60:
            last_minute = time.time()
            with lock:
                if engine is not None:
                    s = engine.snapshot()
                    print(f"[status] {now_iso()} price={market['price']} "
                          f"source={market['source']} ws={market['ws_connected']} "
                          f"stale_paused={runtime['stale_paused']} "
                          f"equity={s['equity']:.2f} pnl={s['equity']-engine.initial_capital:+.2f} "
                          f"lots={s['open_lots']} orders={s['active_entry_orders']} "
                          f"net_delta={s['net_delta_fraction']:.4f} "
                          f"fees={s['fees_paid']:.4f} funding_net={s['funding_net_cashflow']:+.4f} "
                          f"halted={s['halted']}", flush=True)
                    write_daily_report(s)


def write_daily_report(snap=None):
    if engine is None:
        return
    day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    if snap is None:
        snap = engine.snapshot()
    report = {
        "date_utc": day, "mode": "PAPER SIMULATED",
        "equity": snap["equity"], "pnl_vs_initial": snap["equity"] - engine.initial_capital,
        "realized_gross_pnl": snap["realized_gross_pnl"],
        "unrealized_pnl": snap["unrealized_pnl"],
        "fees_paid": snap["fees_paid"],
        "funding_net_cashflow": snap["funding_net_cashflow"],
        "open_lots": snap["open_lots"],
        "active_entry_orders": snap["active_entry_orders"],
        "max_drawdown": snap["max_drawdown"],
        "total_events": len(engine.events),
        "updated_at": now_iso(),
    }
    try:
        os.makedirs(DAILY_DIR, exist_ok=True)
        path = os.path.join(DAILY_DIR, f"daily-report-{day}.json")
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(report, f, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
    except Exception as e:
        print(f"[report] daily report failed: {e}", flush=True)


def save_all():
    os.makedirs(os.path.dirname(os.path.abspath(STATE_PATH)), exist_ok=True)
    engine.export_state(STATE_PATH)
    tmp = META_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(meta, f)
    os.replace(tmp, META_PATH)


def init_engine():
    global engine
    if os.path.exists(STATE_PATH):
        engine = ArithmeticGridEngineV2.restore_state(STATE_PATH)
        if os.path.exists(META_PATH):
            with open(META_PATH, encoding="utf-8") as f:
                meta.update(json.load(f))
        print(f"[init] restored PAPER state equity={engine.equity():.2f} p0={engine.p0}",
              flush=True)
        return
    # First start: anchor p0 at Binance live price (retry until available).
    while True:
        try:
            price = rest_price()
            break
        except Exception as e:
            print(f"[init] waiting Binance live price: {e}", flush=True)
            time.sleep(5)
    engine = ArithmeticGridEngineV2(p0=price)  # all other params = V2.0 defaults
    engine.generate_window(price)
    save_all()
    print(f"[init] fresh PAPER engine capital=1000 p0(anchor)={price} "
          f"step={engine.step:.4f} initial_orders={len(engine.orders)}", flush=True)


def status_payload():
    with lock:
        snap = engine.snapshot()
        active = [{"order_id": o.order_id, "client_order_id": o.client_order_id,
                   "side": o.side, "level": o.level, "price": o.price,
                   "quantity": o.quantity, "filled_quantity": o.filled_quantity,
                   "remaining": o.remaining, "notional": o.remaining * o.price,
                   "status": o.status, "execution": "PAPER SIMULATED"}
                  for o in sorted(engine.orders.values(), key=lambda x: x.created_seq)
                  if o.status in ("NEW", "PARTIALLY_FILLED")]
        lots = [{"lot_id": l.lot_id, "side": l.side, "entry_level": l.entry_level,
                 "entry_price": l.entry_price, "quantity": l.quantity,
                 "remaining_quantity": l.remaining_quantity,
                 "notional": l.remaining_quantity * engine.last_price,
                 "tp_price": l.tp_price, "entry_fee": l.entry_fee,
                 "funding_paid": l.funding_paid, "status": l.status,
                 "execution": "PAPER SIMULATED"}
                for l in engine.lots.values() if l.status == "OPEN"]
        maker_fees = taker_fees = realized_net = 0.0
        for ev in engine.events:
            if ev["event"] == "ENTRY_FILL":
                if ev.get("liquidity") == "TAKER": taker_fees += ev["fee"]
                else: maker_fees += ev["fee"]
            elif ev["event"] == "EXIT_FILL":
                if ev.get("liquidity") == "TAKER": taker_fees += ev["exit_fee"]
                else: maker_fees += ev["exit_fee"]
                realized_net += ev["net_pnl"]
        recent = []
        for e in engine.events:
            if e["event"] in ("ORDER_CREATED", "ORDER_CANCELED", "ENTRY_FILL",
                              "EXIT_FILL", "FUNDING_SETTLEMENT"):
                recent.append({**e, "execution": "PAPER SIMULATED"})
        keys = [(o["side"], o["level"]) for o in active]
        return {
            "strategy": "ETHUSDT Grid Engine V2.0",
            "mode": "LOCAL PAPER",
            "market_data": "BINANCE LIVE",
            "trading_execution": "LOCAL SIMULATION",
            "binance_api_key": "NOT REQUIRED",
            "real_orders": "DISABLED",
            "running": runtime["running"], "started_at": runtime["started_at"],
            "last_cycle_at": runtime["last_cycle_at"], "cycles": runtime["cycles"],
            "market": {**market,
                       "stale_paused": runtime["stale_paused"],
                       "tick_age_sec": (time.time() - market["last_tick_at"])
                       if market["last_tick_at"] else None},
            "price": market["price"], "p0_anchor": engine.p0,
            "grid_step": engine.step, "initial_capital": engine.initial_capital,
            "balance": snap["balance"], "equity": snap["equity"],
            "pnl": snap["equity"] - engine.initial_capital,
            "realized_net_pnl": realized_net,
            "realized_gross_pnl": snap["realized_gross_pnl"],
            "unrealized_pnl": snap["unrealized_pnl"],
            "fees_paid": snap["fees_paid"], "maker_fees": maker_fees,
            "taker_fees": taker_fees,
            "funding_rate": market["funding_rate"],
            "next_funding_time": market["next_funding_time"],
            "funding_net_cashflow": snap["funding_net_cashflow"],
            "net_delta_fraction": snap["net_delta_fraction"],
            "net_delta_limit": engine.nd_limit,
            "long_position_notional": snap["long_position_notional"],
            "short_position_notional": snap["short_position_notional"],
            "pending_buy_notional": snap["pending_buy_notional"],
            "pending_sell_notional": snap["pending_sell_notional"],
            "halted": snap["halted"], "halt_reason": snap["halt_reason"],
            "current_drawdown": snap["current_drawdown"],
            "max_drawdown": snap["max_drawdown"],
            "active_orders": active, "open_lots": lots,
            "recent_events": recent[-20:],
            "health_checks": {
                "duplicate_orders": len(keys) != len(set(keys)),
                "lots_without_tp": [l["lot_id"] for l in lots if not l["tp_price"]],
                "orders_off_grid": [o["order_id"] for o in active
                                    if abs(o["price"] - engine.grid_price(o["level"])) > 1e-6],
                "fill_type": "PAPER SIMULATED maker fills, not Binance exchange fills",
            },
        }


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path.startswith("/health"):
            body, code = b'{"ok":true}', 200
        elif self.path.startswith("/status"):
            try:
                body = json.dumps(status_payload(), ensure_ascii=False).encode()
                code = 200
            except Exception as e:
                body = json.dumps({"error": str(e)}).encode(); code = 500
        else:
            body = b'{"service":"eth-grid-paper","mode":"LOCAL PAPER","endpoints":["/health","/status"]}'
            code = 200
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


if __name__ == "__main__":
    for line in BANNER:
        print(line, flush=True)
    init_engine()
    runtime["running"] = True
    runtime["started_at"] = now_iso()
    threading.Thread(target=ws_loop, args=(WS_MARKET_PATH, "market", "ws_connected"),
                     daemon=True).start()
    threading.Thread(target=ws_loop, args=(WS_PUBLIC_PATH, "public", "ws_public_connected"),
                     daemon=True).start()
    threading.Thread(target=rest_loop, daemon=True).start()
    threading.Thread(target=watchdog_loop, daemon=True).start()
    print(f"[init] listening on :{PORT}", flush=True)
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
