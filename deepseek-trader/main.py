import os, time, json, urllib.request, math
from datetime import datetime, timezone

API_KEY=os.environ.get("DEEPSEEK_API_KEY","")
COINS = ["BTCUSDT","ETHUSDT","SOLUSDT","BNBUSDT","DOGEUSDT","XRPUSDT"]
START = 2000.0
MAX_LEV = 10
STATE = os.environ.get("STATE_PATH") or ("/data/state.json" if os.path.isdir("/data") else "state.json")
SEED = os.path.join(os.path.dirname(os.path.abspath(__file__)), "seed_state.json")
REGIME="range"
STATUS = {"running": True, "started_at": None, "last_cycle_at": None, "equity": None, "positions": [], "halted": None, "error": None}

def log(*a): print(datetime.now(timezone.utc).isoformat(), *a, flush=True)
def get(url):
    req = urllib.request.Request(url, headers={"User-Agent":"Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=15) as r: return json.loads(r.read())

def klines(sym, interval, limit=100):
    inst = sym.replace("USDT","-USDT-SWAP")
    bar = "5m" if interval=="5m" else "4H"
    d = get(f"https://www.okx.com/api/v5/market/candles?instId={inst}&bar={bar}&limit={limit}")
    rows = list(reversed(d["data"]))
    return [[r[0],r[1],r[2],r[3],r[4],r[5]] for r in rows]

def ema(vals, n):
    k = 2/(n+1); e = vals[0]
    for v in vals[1:]: e = v*k + e*(1-k)
    return e

def rsi(vals, n=14):
    g = l = 0.0
    for i in range(-n, 0):
        d = vals[i]-vals[i-1]; g += max(d,0); l += max(-d,0)
    return 100.0 if l == 0 else 100-100/(1+(g/n)/(l/n))

def macd(vals):
    return ema(vals,12)-ema(vals,26)

def market():
    out = {}
    for s in COINS:
        k5 = klines(s,"5m"); k4 = klines(s,"4h",60)
        c5 = [float(x[4]) for x in k5]; c4 = [float(x[4]) for x in k4]
        vol = [float(x[5]) if len(x)>5 else 0 for x in k5]
        try:
            fr = get(f"https://www.okx.com/api/v5/public/funding-rate?instId={s.replace('USDT','-USDT-SWAP')}")
            funding = round(float(fr["data"][0]["fundingRate"])*100,4)
        except Exception: funding = None
        ls_ratio=oi=None
        try:
            ccy=s.replace("USDT","")
            d=get(f"https://www.okx.com/api/v5/rubik/stat/contracts/long-short-account-ratio?ccy={ccy}&period=1H")
            ls_ratio=round(float(d["data"][0][1]),3)
        except Exception: pass
        try:
            d=get(f"https://www.okx.com/api/v5/public/open-interest?instId={s.replace('USDT','-USDT-SWAP')}")
            oi=round(float(d["data"][0]["oiUsd"])/1e6,1)
        except Exception: pass
        out[s] = {"price": c5[-1], "funding_pct": funding,
                  "vol_ratio": round((sum(vol[-3:])/3)/max(sum(vol[-24:])/24,1e-9),2) if vol else None,
                  "ema20_5m": round(ema(c5,20),4), "ema50_5m": round(ema(c5,50),4),
                  "macd_5m": round(macd(c5),4), "rsi_5m": round(rsi(c5),1),
                  "rsi_4h": round(rsi(c4),1), "macd_4h": round(macd(c4),4),
                  "long_short_ratio":ls_ratio,"open_interest_musd":oi,"chg_1h_pct": round((c5[-1]/c5[-13]-1)*100,2), "chg_24h_pct": round((c5[-1]/c4[-7]-1)*100,2)}
    return out

def load():
    try: return json.load(open(STATE))
    except Exception:
        try:
            seed=json.load(open(SEED)); save(seed); log("seeded state from seed_state.json, positions", list(seed.get("positions",{}))); return seed
        except Exception: return {"cash": START, "positions": {}, "trades": [], "day": "", "day_start_equity": START, "halted": False}
def save(s):
    d=os.path.dirname(os.path.abspath(STATE)); os.makedirs(d, exist_ok=True)
    tmp=STATE+".tmp"; json.dump(s, open(tmp,"w"), indent=1); os.replace(tmp, STATE)

def equity(s, m):
    eq = s["cash"]
    for sym,p in s["positions"].items():
        eq += p["margin"] + p["dir"]*(m[sym]["price"]/p["entry"]-1)*p["notional"]
    return eq

SYSTEM = """You are an autonomous trading agent (simulated crypto perpetuals, aggressive profile). Coins: BTC,ETH,SOL,BNB,DOGE,XRP.
Each cycle you get: market regime (BTC 4h trend), per-coin indicators incl funding rate and volume ratio, a quant pre-screen score per coin (higher=better setup), account, positions with unrealized PnL, and your fear/greed index, long/short ratio, open interest, a full trade-review summary (win rate/PnL by direction, exit reason, coin, regime, confidence) and last 10 closed trades - learn from losses, favor historically profitable setups, do not repeat failed ones. Extreme fear/greed and crowded long/short ratio are contrarian warnings.
Rules: leverage 1-10x. Only open when confidence >= 50. Prefer fewer, larger, high-conviction positions; fees eat frequent small trades. Avoid opening longs when funding_pct > 0.05 (crowded longs) or shorts when funding_pct < -0.05. In downtrend regime prefer shorts or hold; in uptrend prefer longs on pullbacks. Every position needs take-profit and stop-loss. Close positions whose thesis is invalidated.
Output ONLY JSON: {"decisions":[{"coin":"BTCUSDT","action":"open_long|open_short|close|hold","confidence":75,"leverage":5,"margin_usdt":300,"take_profit":0,"stop_loss":0,"reason":"short"}]}"""

def fear_greed():
    try:
        d=get("https://api.alternative.me/fng/?limit=1")
        return {"value":int(d["data"][0]["value"]),"label":d["data"][0]["value_classification"]}
    except Exception: return None

def review_summary(s):
    tr=s.get("trades",[])
    if not tr: return {"closed":0}
    def stats(rows):
        if not rows: return None
        w=[r for r in rows if r.get("pnl",0)>0]
        return {"n":len(rows),"win_rate":round(len(w)/len(rows),2),"pnl":round(sum(r.get("pnl",0) for r in rows),2)}
    by={}
    for key in ("dir","reason","coin","regime"):
        groups={}
        for r in tr: groups.setdefault(str(r.get(key,"?")),[]).append(r)
        by[key]={k:stats(v) for k,v in groups.items()}
    hi=[r for r in tr if (r.get("confidence") or 0)>=75]; lo=[r for r in tr if 0<(r.get("confidence") or 0)<75]
    return {"closed":len(tr),"overall":stats(tr),"by":by,"confidence>=75":stats(hi),"confidence<75":stats(lo),
            "lesson":"Favor setups with positive pnl/win_rate in review; avoid repeating negative groups."}

def decide(m, s, eq):
    btc = m["BTCUSDT"]
    global REGIME; regime = REGIME = "uptrend" if btc["macd_4h"]>0 and btc["rsi_4h"]>50 else ("downtrend" if btc["macd_4h"]<0 and btc["rsi_4h"]<50 else "range")
    for sym,d in m.items():
        score = 50
        score += 15 if d["macd_4h"]>0 else -15
        score += 10 if d["rsi_5m"]<30 else (-10 if d["rsi_5m"]>70 else 0)
        score += 10 if (d.get("vol_ratio") or 1)>1.5 else 0
        score -= 10 if abs(d.get("funding_pct") or 0)>0.05 else 0
        d["quant_score"] = score
    pos = {k:{**v,"upnl":round(v["dir"]*(m[k]["price"]/v["entry"]-1)*v["notional"],2)} for k,v in s["positions"].items()}
    user = json.dumps({"regime": regime, "fear_greed": fear_greed(), "review": review_summary(s), "market": m, "equity_usdt": round(eq,2), "cash_usdt": round(s["cash"],2),
                       "positions": pos, "recent_closed": s["trades"][-10:]})
    payload = {"model":os.environ.get("DEEPSEEK_MODEL","deepseek-flash"),"messages":[{"role":"system","content":SYSTEM},{"role":"user","content":user}],
               "response_format":{"type":"json_object"},"temperature":0.3,"thinking":{"type":"disabled"},"max_tokens":800}
    resp = deepseek("/chat/completions", payload)
    log("usage", resp.get("usage"))
    return json.loads(resp["choices"][0]["message"]["content"])

def pro_review(dec, m, s, eq, regime):
    payload={"model":os.environ.get("DEEPSEEK_PRO_MODEL","deepseek-pro"),
      "messages":[{"role":"system","content":"You are a senior risk reviewer. Approve or veto ONE proposed simulated crypto trade. Veto if crowded positioning, weak trend alignment, poor RR, or historically losing setup. Output ONLY JSON: {\"approve\":true,\"reason\":\"short\"}"},
      {"role":"user","content":json.dumps({"proposal":dec,"regime":regime,"market":m.get(dec.get("coin")),"equity":round(eq,2),"positions":list(s["positions"]),"review":review_summary(s)})}],
      "response_format":{"type":"json_object"},"temperature":0.2,"thinking":{"type":"disabled"},"max_tokens":300}
    resp=deepseek("/chat/completions",payload); log("pro_review usage",resp.get("usage"))
    return json.loads(resp["choices"][0]["message"]["content"])

def deepseek(path, payload=None):
    if not API_KEY: raise RuntimeError("DEEPSEEK_API_KEY env var not set")
    data = json.dumps(payload).encode() if payload else None
    req = urllib.request.Request("https://api.deepseek.com"+path, data=data,
        headers={"Content-Type":"application/json","Authorization":"Bearer "+API_KEY})
    with urllib.request.urlopen(req, timeout=90) as r: return json.loads(r.read())

def balance():
    return deepseek("/user/balance")

def status_server():
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path.rstrip("/") in ("", "/health", "/status"):
                body=json.dumps(STATUS).encode(); self.send_response(200)
            else:
                body=b'{"error":"not found"}'; self.send_response(404)
            self.send_header("Content-Type","application/json"); self.send_header("Access-Control-Allow-Origin","*"); self.send_header("Cache-Control","no-store"); self.send_header("Content-Length",str(len(body))); self.end_headers(); self.wfile.write(body)
        def log_message(self, *a): pass
    port=int(os.environ.get("PORT","8080"))
    ThreadingHTTPServer(("0.0.0.0",port), H).serve_forever()

def main():
    import threading; threading.Thread(target=status_server, daemon=True).start()
    STATUS["started_at"]=datetime.now(timezone.utc).isoformat()
    s = load()
    try: bal = balance()
    except Exception as e: bal = repr(e)
    log("start, state", STATE, "positions", list(s["positions"]), "balance", bal)
    while True:
        try:
            m = market(); eq = equity(s,m)
            today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
            if s["day"] != today: s["day"]=today; s["day_start_equity"]=eq; s["halted"]=False
            if eq < s["day_start_equity"]*0.92: s["halted"]=True
            # TP/SL check
            for sym in list(s["positions"]):
                p = s["positions"][sym]; price = m[sym]["price"]
                hit_tp = (p["dir"]>0 and price>=p["tp"]) or (p["dir"]<0 and price<=p["tp"])
                hit_sl = (p["dir"]>0 and price<=p["sl"]) or (p["dir"]<0 and price>=p["sl"])
                if hit_tp or hit_sl:
                    pnl = p["dir"]*(price/p["entry"]-1)*p["notional"] - p["notional"]*0.0005
                    s["cash"] += p["margin"] + pnl
                    s["trades"].append({"coin":sym,"dir":p["dir"],"pnl":round(pnl,2),"reason":"tp" if hit_tp else "sl","confidence":p.get("confidence"),"regime":p.get("regime"),"open_reason":p.get("open_reason"),"hold_h":round((time.time()-p.get("ts",time.time()))/3600,2),"ts":time.time()})
                    log("CLOSE",sym,"pnl",round(pnl,2), "tp" if hit_tp else "sl"); del s["positions"][sym]
            if not s["halted"]:
                d = decide(m,s,eq)
                for dec in d.get("decisions",[]):
                    sym = dec.get("coin"); act = dec.get("action")
                    if sym not in COINS: continue
                    if act == "close" and sym in s["positions"]:
                        p = s["positions"][sym]; price = m[sym]["price"]
                        pnl = p["dir"]*(price/p["entry"]-1)*p["notional"] - p["notional"]*0.0005
                        s["cash"] += p["margin"] + pnl
                        s["trades"].append({"coin":sym,"dir":p["dir"],"pnl":round(pnl,2),"reason":"ai_close","confidence":p.get("confidence"),"regime":p.get("regime"),"open_reason":p.get("open_reason"),"hold_h":round((time.time()-p.get("ts",time.time()))/3600,2),"ts":time.time()})
                        log("AI CLOSE",sym,round(pnl,2),dec.get("reason")); del s["positions"][sym]
                    elif act in ("open_long","open_short") and sym not in s["positions"] and len(s["positions"])<6:
                        if float(dec.get("confidence",0)) < 50:
                            log("REJECT low confidence",sym,dec.get("confidence")); continue
                        direction0 = 1 if act=="open_long" else -1
                        same = sum(1 for p in s["positions"].values() if p["dir"]==direction0)
                        used = sum(p["margin"] for p in s["positions"].values())
                        if same >= 5:
                            log("REJECT same-direction cap",sym); continue
                        if float(dec.get("confidence",0)) >= 75:
                            try:
                                rv=pro_review(dec,m,s,eq,REGIME)
                                log("PRO REVIEW",sym,rv)
                                if not rv.get("approve"): continue
                            except Exception as e: log("pro_review error, proceeding",repr(e))
                        lev = min(max(int(dec.get("leverage",3)),1),MAX_LEV)
                        margin = min(float(dec.get("margin_usdt",200)),600,s["cash"],max(eq*0.85-used,0))
                        if margin < 20: continue
                        price = m[sym]["price"]; direction = 1 if act=="open_long" else -1
                        tp = float(dec.get("take_profit") or price*(1+direction*0.03))
                        sl = float(dec.get("stop_loss") or price*(1-direction*0.015))
                        s["cash"] -= margin
                        s["positions"][sym] = {"dir":direction,"entry":price,"margin":margin,"notional":margin*lev,"lev":lev,"tp":tp,"sl":sl,"ts":time.time(),"confidence":dec.get("confidence"),"regime":REGIME,"open_reason":dec.get("reason")}
                        log("OPEN",sym,act,"lev",lev,"margin",margin,"@",price,"tp",tp,"sl",sl,dec.get("reason"))
            save(s)
            bal = balance(); eq_now=round(equity(s,m),2)
            details=[]
            for sym,p in s["positions"].items():
                price=m[sym]["price"]; upnl=p["dir"]*(price/p["entry"]-1)*p["notional"]
                details.append({"coin":sym,"dir":p["dir"],"side":"long" if p["dir"]>0 else "short","entry":p["entry"],"mark":price,"lev":p["lev"],"margin":round(p["margin"],2),"notional":round(p["notional"],2),"tp":p["tp"],"sl":p["sl"],"upnl":round(upnl,2),"upnl_pct":round(upnl/p["margin"]*100,2) if p["margin"] else 0,"confidence":p.get("confidence"),"regime":p.get("regime"),"open_reason":p.get("open_reason"),"opened_at":p.get("ts")})
            STATUS.update(last_cycle_at=datetime.now(timezone.utc).isoformat(), equity=eq_now,
                          positions=list(s["positions"]), position_details=details, recent_closed=s["trades"][-10:],
                          regime=REGIME, halted=s["halted"], error=None, cash=round(s["cash"],2))
            log("equity",eq_now,"positions",list(s["positions"]),"halted",s["halted"],"deepseek_balance",bal)
        except Exception as e:
            STATUS["error"]=repr(e); log("error",repr(e))
        time.sleep(180)

if __name__ == "__main__":
    main()
