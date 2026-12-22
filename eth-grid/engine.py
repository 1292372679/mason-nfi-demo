"""ETHUSDT Arithmetic Grid Research Engine V2.0

PAPER / BACKTEST ONLY. This file does NOT connect to Binance and cannot place live orders.

Improvements over V1.1:
- Separate maker/taker fee assumptions; configurable funding events.
- Explicit order lifecycle incl. partial fills and deterministic client IDs.
- Conservative touch-based paper fills with configurable participation fraction.
  This is NOT an order-book queue simulator; use trades/order-book data for better realism.
- Per-lot take-profit, fee-aware TP distance, reduce-only intent represented internally.
- Exposure, gross-notional, daily-loss and drawdown circuit breakers.
- Equity / drawdown / funding / fee accounting.
- Atomic JSON state save and validated restore.
- Tick-size and quantity-step rounding helpers.

Research assumptions (not verified original strategy rules): arithmetic grid, long bids below
market, short offers above market, Net Delta=(long notional-short notional)/initial capital.
"""
from __future__ import annotations
from dataclasses import dataclass, asdict
from typing import Dict, List, Optional, Any
import json, math, os, tempfile, hashlib

@dataclass
class Order:
    order_id: str
    client_order_id: str
    side: str                 # BUY opens LONG; SELL opens SHORT
    level: int
    price: float
    quantity: float
    filled_quantity: float = 0.0
    status: str = "NEW"      # NEW / PARTIALLY_FILLED / FILLED / CANCELED / REJECTED
    maker_only: bool = True
    created_seq: int = 0

    @property
    def remaining(self) -> float:
        return max(0.0, self.quantity - self.filled_quantity)

@dataclass
class Lot:
    lot_id: str
    side: str                # LONG / SHORT
    entry_level: int
    entry_price: float
    quantity: float
    remaining_quantity: float
    tp_price: float
    entry_fee: float
    funding_paid: float = 0.0
    status: str = "OPEN"

class ArithmeticGridEngineV2:
    VERSION = "2.0.0"
    def __init__(self, capital=1000.0, symbol="ETHUSDT", p0=3000.0, n=100,
                 one_side_span=0.01, take_profit_steps=2, window=3,
                 maker_fee_rate=0.0002, taker_fee_rate=0.0005,
                 min_net_profit_fraction=0.0002, leverage_cap=2.0,
                 long_budget_fraction=0.5, short_budget_fraction=0.5,
                 net_delta_limit=0.15, quantity_step=0.001, min_quantity=0.001,
                 price_tick=0.01, fill_participation=1.0,
                 max_drawdown_fraction=0.10, max_daily_loss_fraction=0.03):
        if capital <= 0 or p0 <= 0 or n <= 0 or window <= 0: raise ValueError("capital/p0/n/window must be positive")
        if not 0 < one_side_span < 1: raise ValueError("one_side_span must be in (0,1)")
        if take_profit_steps < 1 or leverage_cap <= 0: raise ValueError("invalid TP/leverage")
        if abs(long_budget_fraction + short_budget_fraction - 1) > 1e-9: raise ValueError("budget fractions must sum to 1")
        if not (0 <= maker_fee_rate < 1 and 0 <= taker_fee_rate < 1): raise ValueError("invalid fee rate")
        if not 0 < fill_participation <= 1: raise ValueError("fill_participation must be in (0,1]")
        if not 0 < max_drawdown_fraction < 1 or not 0 < max_daily_loss_fraction < 1: raise ValueError("invalid loss limits")
        self.initial_capital=float(capital); self.capital=float(capital); self.symbol=symbol
        self.p0=float(p0); self.n=int(n); self.span=float(one_side_span); self.s=int(take_profit_steps); self.window=int(window)
        self.maker_fee=float(maker_fee_rate); self.taker_fee=float(taker_fee_rate); self.min_net=float(min_net_profit_fraction)
        self.gross_cap=self.initial_capital*float(leverage_cap)
        self.long_budget=self.gross_cap*long_budget_fraction; self.short_budget=self.gross_cap*short_budget_fraction
        self.nd_limit=float(net_delta_limit); self.qty_step=float(quantity_step); self.min_qty=float(min_quantity); self.price_tick=float(price_tick)
        if min(self.qty_step,self.min_qty,self.price_tick) <= 0: raise ValueError("precision values must be positive")
        self.fill_participation=float(fill_participation); self.max_dd=float(max_drawdown_fraction); self.max_daily_loss=float(max_daily_loss_fraction)
        self.step=self.p0*self.span/self.n; self.last_price=self.p0
        self.orders: Dict[str,Order]={}; self.lots: Dict[str,Lot]={}; self.events: List[dict]=[]
        self.realized_gross=0.0; self.fees_paid=0.0; self.funding_net=0.0
        self._order_seq=0; self._lot_seq=0; self.peak_equity=self.initial_capital; self.max_drawdown=0.0
        self.day_key=None; self.day_start_equity=self.initial_capital; self.daily_halted=False; self.halted=False; self.halt_reason=None
        self._record("INIT", version=self.VERSION)

    def _record(self,event,**fields): self.events.append({"event":event,**fields})
    def _floor_step(self,x,step): return math.floor((x+1e-12)/step)*step
    def round_qty(self,q): return self._floor_step(q,self.qty_step)
    def round_price(self,p,side):
        # Conservative passive price rounding: BUY down, SELL up.
        units=p/self.price_tick
        return (math.floor(units+1e-12) if side=="BUY" else math.ceil(units-1e-12))*self.price_tick
    def grid_price(self,k):
        if abs(k)>self.n: raise ValueError("grid level outside range")
        return self.round_price(self.p0+k*self.step,"BUY" if k<0 else "SELL")
    def level_for_price(self,p): return int(round((p-self.p0)/self.step))
    def fee_break_even_fraction(self, entry_fee=None, exit_fee=None):
        a=self.maker_fee if entry_fee is None else entry_fee; b=self.maker_fee if exit_fee is None else exit_fee
        # Long: q*x - a*q*P - b*q*P*(1+x)=0
        return (a+b)/(1-b)
    def fee_safe_tp_steps(self,entry):
        # Conservative same-rate maker estimate plus configured net target.
        required=(self.fee_break_even_fraction()+self.min_net)/(1-self.maker_fee)
        return max(self.s, math.ceil(entry*required/self.step-1e-12))
    def tp_price(self,entry,side):
        d=self.fee_safe_tp_steps(entry)*self.step
        raw=entry+d if side=="LONG" else entry-d
        return self.round_price(raw,"SELL" if side=="LONG" else "BUY")

    def _open_notional(self,side=None):
        return sum(l.remaining_quantity*self.last_price for l in self.lots.values() if l.status=="OPEN" and (side is None or l.side==side))
    def _pending_notional(self,side=None):
        return sum(o.remaining*o.price for o in self.orders.values() if o.status in ("NEW","PARTIALLY_FILLED") and (side is None or o.side==side))
    def net_delta(self): return (self._open_notional("LONG")-self._open_notional("SHORT"))/self.initial_capital
    def unrealized_pnl(self):
        p=self.last_price
        return sum((p-l.entry_price)*l.remaining_quantity if l.side=="LONG" else (l.entry_price-p)*l.remaining_quantity for l in self.lots.values() if l.status=="OPEN")
    def equity(self): return self.capital+self.unrealized_pnl()
    def _update_risk(self):
        eq=self.equity(); self.peak_equity=max(self.peak_equity,eq)
        dd=(self.peak_equity-eq)/self.peak_equity if self.peak_equity>0 else 1.0
        self.max_drawdown=max(self.max_drawdown,dd)
        if dd>=self.max_dd: self.halted=True; self.halt_reason="MAX_DRAWDOWN"
        if self.day_start_equity>0 and (self.day_start_equity-eq)/self.day_start_equity>=self.max_daily_loss:
            self.daily_halted=True; self.halt_reason="MAX_DAILY_LOSS"
        if self.halted or self.daily_halted: self.cancel_entry_orders("RISK_HALT")
    def cancel_entry_orders(self,reason="CANCEL_REQUEST"):
        for o in self.orders.values():
            if o.status in ("NEW","PARTIALLY_FILLED"):
                o.status="CANCELED"; self._record("ORDER_CANCELED",order_id=o.order_id,reason=reason,remaining=o.remaining)
    def _side_allowed(self,side,notional):
        pos=self._open_notional(side); pend=self._pending_notional("BUY" if side=="LONG" else "SELL")
        budget=self.long_budget if side=="LONG" else self.short_budget
        if pos+pend+notional>budget+1e-8: return False
        if self._open_notional()+self._pending_notional()+notional>self.gross_cap+1e-8: return False
        nd=self.net_delta()
        if side=="LONG" and nd>=self.nd_limit: return False
        if side=="SHORT" and nd<=-self.nd_limit: return False
        return True
    def generate_window(self,current_price):
        self.last_price=float(current_price); self._update_risk()
        if self.halted or self.daily_halted: return []
        cur=self.level_for_price(self.last_price)
        bids=sorted([k for k in range(-self.n,self.n+1) if k<cur and self.grid_price(k)<self.last_price],key=lambda k:self.last_price-self.grid_price(k))[:self.window]
        asks=sorted([k for k in range(-self.n,self.n+1) if k>cur and self.grid_price(k)>self.last_price],key=lambda k:self.grid_price(k)-self.last_price)[:self.window]
        target={("BUY",k) for k in bids}|{("SELL",k) for k in asks}
        for o in self.orders.values():
            if o.status in ("NEW","PARTIALLY_FILLED") and (o.side,o.level) not in target:
                o.status="CANCELED"; self._record("ORDER_CANCELED",order_id=o.order_id,reason="OUTSIDE_WINDOW",remaining=o.remaining)
        active={(o.side,o.level) for o in self.orders.values() if o.status in ("NEW","PARTIALLY_FILLED")}
        made=[]
        for side,levels in (("BUY",bids),("SELL",asks)):
            count=sum(1 for o in self.orders.values() if o.side==side and o.status in ("NEW","PARTIALLY_FILLED"))
            for k in levels:
                if count>=self.window: break
                if (side,k) in active: continue
                px=self.grid_price(k); budget=(self.long_budget if side=="BUY" else self.short_budget)/self.window
                qty=self.round_qty(budget/px); notion=qty*px
                if qty<self.min_qty or not self._side_allowed("LONG" if side=="BUY" else "SHORT",notion): continue
                self._order_seq+=1
                cid=f"{self.symbol[:5]}-{side[0]}-{k:+04d}-{self._order_seq:08d}"
                oid=f"PAPER-{self._order_seq:08d}"
                o=Order(oid,cid,side,k,px,qty,created_seq=self._order_seq)
                self.orders[oid]=o; made.append(o); active.add((side,k)); count+=1
                self._record("ORDER_CREATED",order_id=oid,client_order_id=cid,side=side,level=k,price=px,quantity=qty,post_only=True)
        return made

    def _apply_entry_fill(self,o,qty,fill_price,liquidity="MAKER"):
        qty=min(qty,o.remaining)
        if qty<=0: return
        fee_rate=self.maker_fee if liquidity=="MAKER" else self.taker_fee
        fee=qty*fill_price*fee_rate; self.fees_paid+=fee; self.capital-=fee
        side="LONG" if o.side=="BUY" else "SHORT"
        self._lot_seq+=1; lid=f"{self.symbol}-LOT-{self._lot_seq:08d}"
        lot=Lot(lid,side,o.level,fill_price,qty,qty,self.tp_price(fill_price,side),fee)
        self.lots[lid]=lot; o.filled_quantity+=qty
        o.status="FILLED" if o.remaining<=1e-12 else "PARTIALLY_FILLED"
        self._record("ENTRY_FILL",order_id=o.order_id,lot_id=lid,side=side,price=fill_price,quantity=qty,fee=fee,liquidity=liquidity,order_status=o.status)
    def _close_lot(self,l,qty,px,liquidity="MAKER",reason="TAKE_PROFIT"):
        qty=min(qty,l.remaining_quantity)
        if qty<=0:return
        gross=qty*(px-l.entry_price) if l.side=="LONG" else qty*(l.entry_price-px)
        fee_rate=self.maker_fee if liquidity=="MAKER" else self.taker_fee
        exit_fee=qty*px*fee_rate
        # Entry fee was charged at entry; realized PnL here records gross less exit fee.
        self.capital+=gross-exit_fee; self.realized_gross+=gross; self.fees_paid+=exit_fee
        l.remaining_quantity-=qty
        if l.remaining_quantity<=1e-12: l.remaining_quantity=0.0; l.status="CLOSED"
        self._record("EXIT_FILL",lot_id=l.lot_id,side=l.side,entry=l.entry_price,exit=px,quantity=qty,gross_pnl=gross,exit_fee=exit_fee,entry_fee_allocated=l.entry_fee*(qty/l.quantity),net_pnl=gross-exit_fee-l.entry_fee*(qty/l.quantity),reason=reason,liquidity=liquidity,reduce_only=True)
    def process_price(self,price,available_fill_fraction=None):
        price=float(price)
        if price<=0: raise ValueError("price must be positive")
        self.last_price=price
        frac=self.fill_participation if available_fill_fraction is None else float(available_fill_fraction)
        if not 0<=frac<=1: raise ValueError("available_fill_fraction must be in [0,1]")
        # Existing exits first; touch fill is an optimistic paper assumption, not queue-accurate.
        for l in list(self.lots.values()):
            if l.status!="OPEN": continue
            hit=price>=l.tp_price if l.side=="LONG" else price<=l.tp_price
            if hit:self._close_lot(l,l.remaining_quantity,l.tp_price,"MAKER","TAKE_PROFIT")
        for o in sorted(self.orders.values(),key=lambda x:x.created_seq):
            if o.status not in ("NEW","PARTIALLY_FILLED"): continue
            hit=price<=o.price if o.side=="BUY" else price>=o.price
            if hit and frac>0:
                qty=self.round_qty(o.remaining*frac)
                if qty<self.min_qty and o.remaining>=self.min_qty: qty=self.min_qty
                self._apply_entry_fill(o,min(qty,o.remaining),o.price,"MAKER")
        nd=self.net_delta()
        if nd>=self.nd_limit:
            for o in self.orders.values():
                if o.side=="BUY" and o.status in ("NEW","PARTIALLY_FILLED"):
                    o.status="CANCELED"; self._record("ORDER_CANCELED",order_id=o.order_id,reason="NET_DELTA_LONG_FREEZE")
        elif nd<=-self.nd_limit:
            for o in self.orders.values():
                if o.side=="SELL" and o.status in ("NEW","PARTIALLY_FILLED"):
                    o.status="CANCELED"; self._record("ORDER_CANCELED",order_id=o.order_id,reason="NET_DELTA_SHORT_FREEZE")
        self._update_risk()

    def apply_funding(self,rate,mark_price=None,timestamp=None):
        """Apply one funding settlement. Positive rate: longs pay shorts; negative: shorts pay longs."""
        r=float(rate); p=self.last_price if mark_price is None else float(mark_price)
        if p<=0: raise ValueError("mark price must be positive")
        total=0.0
        for l in self.lots.values():
            if l.status!="OPEN":continue
            notional=l.remaining_quantity*p
            payment=notional*r*(1 if l.side=="LONG" else -1)
            # Positive payment means paid by this account.
            self.capital-=payment; l.funding_paid+=payment; total+=payment
        self.funding_net-=total
        self._record("FUNDING_SETTLEMENT",rate=r,mark_price=p,net_cashflow=-total,timestamp=timestamp)
        self._update_risk(); return -total
    def mark_day(self,day_key):
        if self.day_key is None:self.day_key=day_key; self.day_start_equity=self.equity(); return
        if day_key!=self.day_key:
            self.day_key=day_key; self.day_start_equity=self.equity(); self.daily_halted=False
            if self.halt_reason=="MAX_DAILY_LOSS":self.halt_reason=None
            self._record("NEW_DAY",day=day_key,equity=self.day_start_equity)
    def snapshot(self):
        long_n=self._open_notional("LONG"); short_n=self._open_notional("SHORT")
        pending_buy=self._pending_notional("BUY"); pending_sell=self._pending_notional("SELL")
        eq=self.equity()
        return {"version":self.VERSION,"symbol":self.symbol,"mark_price":self.last_price,"p0":self.p0,"grid_step":self.step,
          "balance":self.capital,"equity":eq,"unrealized_pnl":self.unrealized_pnl(),"realized_gross_pnl":self.realized_gross,
          "fees_paid":self.fees_paid,"funding_net_cashflow":self.funding_net,"net_delta_fraction":self.net_delta(),
          "long_position_notional":long_n,"short_position_notional":short_n,"pending_buy_notional":pending_buy,"pending_sell_notional":pending_sell,
          "gross_committed_including_pending":long_n+short_n+pending_buy+pending_sell,"open_lots":sum(l.status=="OPEN" for l in self.lots.values()),
          "active_entry_orders":sum(o.status in ("NEW","PARTIALLY_FILLED") for o in self.orders.values()),
          "peak_equity":self.peak_equity,"current_drawdown":(self.peak_equity-eq)/self.peak_equity if self.peak_equity else 0,
          "max_drawdown":self.max_drawdown,"halted":self.halted or self.daily_halted,"halt_reason":self.halt_reason}
    def export_state(self,path):
        payload={"version":self.VERSION,"config":{"capital":self.initial_capital,"symbol":self.symbol,"p0":self.p0,"n":self.n,"one_side_span":self.span,
          "take_profit_steps":self.s,"window":self.window,"maker_fee_rate":self.maker_fee,"taker_fee_rate":self.taker_fee,"min_net_profit_fraction":self.min_net,
          "leverage_cap":self.gross_cap/self.initial_capital,"long_budget_fraction":self.long_budget/self.gross_cap,"short_budget_fraction":self.short_budget/self.gross_cap,
          "net_delta_limit":self.nd_limit,"quantity_step":self.qty_step,"min_quantity":self.min_qty,"price_tick":self.price_tick,"fill_participation":self.fill_participation,
          "max_drawdown_fraction":self.max_dd,"max_daily_loss_fraction":self.max_daily_loss},
          "runtime":{"capital":self.capital,"last_price":self.last_price,"realized_gross":self.realized_gross,"fees_paid":self.fees_paid,"funding_net":self.funding_net,
          "order_seq":self._order_seq,"lot_seq":self._lot_seq,"peak_equity":self.peak_equity,"max_drawdown":self.max_drawdown,"day_key":self.day_key,
          "day_start_equity":self.day_start_equity,"daily_halted":self.daily_halted,"halted":self.halted,"halt_reason":self.halt_reason},
          "orders":[asdict(x) for x in self.orders.values()],"lots":[asdict(x) for x in self.lots.values()],"events":self.events}
        directory=os.path.dirname(os.path.abspath(path)); os.makedirs(directory,exist_ok=True)
        fd,tmp=tempfile.mkstemp(prefix=".state_",suffix=".tmp",dir=directory)
        try:
            with os.fdopen(fd,"w",encoding="utf-8") as f:json.dump(payload,f,ensure_ascii=False,indent=2)
            os.replace(tmp,path)
        finally:
            if os.path.exists(tmp):os.remove(tmp)
    @classmethod
    def restore_state(cls,path):
        with open(path,"r",encoding="utf-8") as f:data=json.load(f)
        if data.get("version")!=cls.VERSION:raise ValueError("unsupported state version")
        e=cls(**data["config"]); r=data["runtime"]
        for k,v in r.items():setattr(e,k,v)
        e.orders={x["order_id"]:Order(**x) for x in data["orders"]}
        e.lots={x["lot_id"]:Lot(**x) for x in data["lots"]}
        e.events=data["events"]
        # Validate basic invariants after restore.
        if any(o.filled_quantity<0 or o.filled_quantity>o.quantity+1e-9 for o in e.orders.values()):raise ValueError("invalid restored order quantities")
        if any(l.remaining_quantity<0 or l.remaining_quantity>l.quantity+1e-9 for l in e.lots.values()):raise ValueError("invalid restored lot quantities")
        return e


def run_self_tests():
    e=ArithmeticGridEngineV2()
    assert abs(e.step-0.3)<1e-9
    assert e.fee_break_even_fraction()>0
    assert e.fee_safe_tp_steps(3000)>=2
    orders=e.generate_window(3000)
    assert len(orders)==6 and sum(o.side=="BUY" for o in orders)==3 and sum(o.side=="SELL" for o in orders)==3
    b=next(o for o in orders if o.side=="BUY")
    e.process_price(b.price,available_fill_fraction=0.2)
    assert b.status=="PARTIALLY_FILLED"
    assert any(l.status=="OPEN" for l in e.lots.values())
    # Funding settlement affects cash balance and is recorded.
    before=e.capital; e.apply_funding(0.0001,mark_price=e.last_price); assert e.capital!=before
    # State round-trip preserves orders, lots and account state.
    path=os.path.join(tempfile.gettempdir(),"ethusdt_grid_v2_selftest.json")
    e.export_state(path); restored=ArithmeticGridEngineV2.restore_state(path); os.remove(path)
    assert restored.snapshot()["open_lots"]==e.snapshot()["open_lots"]
    assert abs(restored.capital-e.capital)<1e-9
    assert len(restored.orders)==len(e.orders)
    # Price tick and quantity step helpers.
    assert e.round_price(3000.019,"BUY")<=3000.019
    assert e.round_qty(0.0019)<=0.0019
    return {"tests":"PASS","version":e.VERSION,"grid_step":e.step,"fee_break_even_fraction":e.fee_break_even_fraction(),
      "fee_safe_tp_steps_at_3000":e.fee_safe_tp_steps(3000),"initial_orders":len(orders),"partial_fill_status":b.status,
      "state_restore":"PASS","funding_accounting":"PASS","mode":"PAPER_ONLY"}

if __name__=="__main__":print(json.dumps(run_self_tests(),ensure_ascii=False,indent=2))
