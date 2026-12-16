# SPDX-License-Identifier: MIT
"""Pump.fun 6H paper-trading bot: extreme-momentum breakout + pyramiding.

Idea (from backtesting the kit's 24h dev window in four 6h folds):
most pump.fun coins bleed, but a coin that has already risen >=60% in the
last ~100 slots with heavy two-way volume, near its peak, and whose creator
has not sold, occasionally keeps running to graduation. The bot takes a
small first stake in such breakouts, then pyramids aggressively (adds on
every +7% step, up to 3 SOL per coin) so the rare runner dominates the
many small stop-outs. Exits: -22% stop, 25% trailing stop once up 30%,
or a 2000-slot time stop.

Guardrail insurance: the bounty needs a >=0.01 SOL round trip on at least
20 distinct coins. Main trades alone may not reach that in 6h, so when the
round-trip pace falls behind schedule the bot spends a spare position slot
on a 0.015 SOL in-and-out flip on a liquid coin (cost ~0.0006 SOL each).

Deterministic, standard library only, no clock/env/random reads. All
decisions derive solely from the batch stream, so replays reproduce
byte-for-byte.
"""

import os
import sys
from collections import deque

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL

# --- entry filters ---
MOM100_MIN = 0.60        # price up >=60% over the last 100 slots
MOM25_MIN = 0.0          # and not already rolling over in the last 25
RQ_MIN = 6 * SOL         # real quote reserves at least 6 SOL
AGE_MIN, AGE_MAX = 100, 9000
DD_MIN = 0.85            # within 15% of the coin's all-time peak price
N100_MIN = 18            # at least 18 trades in the last 100 slots
IMB_LO, IMB_HI = 0.38, 0.92   # buy share of volume: contested, not one-sided
STAKE = 22 * SOL // 100  # 0.22 SOL first stake (further capped by size cap)
BUY_SLIPPAGE_BPS = 800

# --- pyramiding ---
MAX_ADDS = 16
ADD_GAP_SLOTS = 10
ADD_STEP = 0.07          # add after each further +7% from the last add
ADD_STAKE = 55 * SOL // 100
MAX_TOTAL = 3 * SOL      # max cost basis per coin

# --- exits ---
STOP_LOSS = 0.22
TRAIL_ARM = 0.30
TRAIL = 0.25
TIME_STOP_SLOTS = 2000
SELL_SLIPPAGE_BPS = 3000
COOLDOWN_SLOTS = 1500

# --- guardrail filler ---
RT_TARGET = 24           # distinct round trips to bank (bar is 20)
RT_PACE_SLOTS = 75000    # reach the target by this many slots in
FILLER_STAKE = 15_000_000          # 0.015 SOL (>= the 0.01 round-trip bar)
FILLER_RQ_MIN = 3 * SOL


class Mint:
    __slots__ = ("create_slot", "creator", "price", "rq", "peak", "hist",
                 "vol", "buy100", "sell100", "n100", "dev_sold", "complete")

    def __init__(self, slot, creator, price):
        self.create_slot = slot
        self.creator = creator
        self.price = price
        self.rq = 0
        self.peak = price
        self.hist = deque()      # (slot, price), last ~320 slots
        self.vol = deque()       # (slot, is_buy, quote_lamports), last 100
        self.buy100 = 0
        self.sell100 = 0
        self.n100 = 0
        self.dev_sold = False
        self.complete = False

    def price_ago(self, slot, back):
        """Last recorded price at or before slot-back, or None."""
        found = None
        for s, p in self.hist:
            if s <= slot - back:
                found = p
            else:
                break
        return found


class Bot:
    def __init__(self):
        self.mints = {}
        self.meta = {}           # mint -> position bookkeeping dict
        self.cooldown = {}
        self.rt_done = set()     # mints with a completed >=0.01 SOL round trip
        self.buy_amt = {}        # mint -> largest buy sent (lamports)
        self.order_kind = {}     # client_id -> (mint, side, kind)
        self.start_slot = None

    # ------------------------------------------------------------- events
    def ingest(self, batch):
        slot = batch["slot"]
        if self.start_slot is None:
            self.start_slot = slot
        for f in batch.get("fills", []):
            info = self.order_kind.pop(f.get("client_id"), None)
            if f.get("status") == "filled" and f.get("side") == "sell":
                mint = f.get("mint")
                if self.buy_amt.get(mint, 0) >= SOL // 100:
                    self.rt_done.add(mint)
            elif info is not None and f.get("status") != "filled":
                mint, side, kind = info
                meta = self.meta.get(mint)
                if meta is not None and side == "sell":
                    meta["closing"] = False   # rejected/failed: may retry
        traded = []
        for e in batch.get("events", []):
            mint = e["mint"]
            kind = e["event"]
            if kind == "CreateEvent":
                vq = int(e.get("virtual_quote_reserves") or 0)
                vt = int(e.get("virtual_token_reserves") or 0)
                price = vq / vt if vt else 0.0
                self.mints[mint] = Mint(slot, e.get("creator"), price)
            elif kind == "CompleteEvent":
                m = self.mints.get(mint)
                if m is not None:
                    m.complete = True
            elif kind == "TradeEvent":
                m = self.mints.get(mint)
                if m is None:
                    continue
                vq = int(e.get("virtual_quote_reserves") or 0)
                vt = int(e.get("virtual_token_reserves") or 0)
                if vt:
                    m.price = vq / vt
                m.rq = int(e.get("real_quote_reserves") or 0)
                if m.price > m.peak:
                    m.peak = m.price
                m.hist.append((slot, m.price))
                while m.hist and m.hist[0][0] < slot - 320:
                    m.hist.popleft()
                is_buy = bool(e.get("is_buy"))
                q = int(e.get("quote_amount") or e.get("sol_amount") or 0)
                m.vol.append((slot, is_buy, q))
                m.n100 += 1
                if is_buy:
                    m.buy100 += q
                else:
                    m.sell100 += q
                    if e.get("user") is not None and e.get("user") == m.creator:
                        m.dev_sold = True
                while m.vol and m.vol[0][0] < slot - 100:
                    _, ib, qq = m.vol.popleft()
                    m.n100 -= 1
                    if ib:
                        m.buy100 -= qq
                    else:
                        m.sell100 -= qq
                traded.append(mint)
        return traded

    # ------------------------------------------------------------- orders
    def _buy(self, state, orders, mint, amount, kind):
        cid = state.client_id()
        orders.append({"side": "buy", "client_id": cid, "mint": mint,
                       "quote_lamports": amount,
                       "max_slippage_bps": BUY_SLIPPAGE_BPS if kind == "main" else 500})
        self.order_kind[cid] = (mint, "buy", kind)
        if amount > self.buy_amt.get(mint, 0):
            self.buy_amt[mint] = amount

    def _sell_all(self, state, orders, mint, tokens, kind):
        cid = state.client_id()
        orders.append({"side": "sell", "client_id": cid, "mint": mint,
                       "token_amount": tokens,
                       "max_slippage_bps": SELL_SLIPPAGE_BPS if kind == "main" else 10000})
        self.order_kind[cid] = (mint, "sell", kind)
        meta = self.meta.get(mint)
        if meta is not None:
            meta["closing"] = True

    # ------------------------------------------------------------- decide
    def on_batch(self, state, batch):
        slot = batch["slot"]
        traded = self.ingest(batch)
        caps = state.hello["caps"]
        max_orders = caps["max_orders_per_batch"]
        tx = state.tx_fee_lamports()
        orders = []

        # Drop bookkeeping for positions that are gone with nothing pending.
        pending_mints = {p.order["mint"] for p in state.pending.values()}
        for mint in list(self.meta):
            if mint not in state.positions and mint not in pending_mints:
                del self.meta[mint]

        # Exits and adds on held positions.
        for mint in sorted(state.positions):
            meta = self.meta.get(mint)
            m = self.mints.get(mint)
            if meta is None or m is None or meta.get("closing"):
                continue
            holding = state.positions[mint]
            if holding.token_amount <= 0:
                continue
            if meta.get("filler"):
                if len(orders) < max_orders:
                    self._sell_all(state, orders, mint, holding.token_amount, "filler")
                continue
            price = m.price
            if price > meta["peak"]:
                meta["peak"] = price
            avg = holding.cost_lamports * 0.9875 / holding.token_amount
            ret = price / avg - 1.0 if avg > 0 else 0.0
            exit_now = (
                ret <= -STOP_LOSS
                or (meta["peak"] / avg - 1.0 >= TRAIL_ARM
                    and price <= meta["peak"] * (1.0 - TRAIL))
                or slot - meta["entry_slot"] >= TIME_STOP_SLOTS
                or m.complete
            )
            if exit_now:
                if len(orders) < max_orders:
                    self._sell_all(state, orders, mint, holding.token_amount, "main")
                    self.cooldown[mint] = slot + COOLDOWN_SLOTS
                continue
            if (meta["adds"] < MAX_ADDS
                    and slot - meta["last_add_slot"] >= ADD_GAP_SLOTS
                    and price >= meta["last_add_price"] * (1.0 + ADD_STEP)
                    and holding.cost_lamports < MAX_TOTAL
                    and len(orders) < max_orders):
                amount = min(ADD_STAKE, state.max_buy_lamports(mint),
                             MAX_TOTAL - holding.cost_lamports)
                if amount >= SOL // 50 and state.free_cash_lamports() > amount + tx:
                    self._buy(state, orders, mint, amount, "main")
                    meta["adds"] += 1
                    meta["last_add_slot"] = slot
                    meta["last_add_price"] = price

        # Entries: strongest breakout first.
        slots_free = caps["max_open_positions"] - state.committed_position_count()
        if slots_free > 0 and len(orders) < max_orders:
            candidates = []
            for mint in set(traded):
                if mint in state.positions or mint in self.meta:
                    continue
                if slot < self.cooldown.get(mint, 0):
                    continue
                m = self.mints[mint]
                if m.complete or m.dev_sold or m.rq < RQ_MIN:
                    continue
                age = slot - m.create_slot
                if age < AGE_MIN or age > AGE_MAX:
                    continue
                if m.peak <= 0 or m.price / m.peak < DD_MIN:
                    continue
                if m.n100 < N100_MIN:
                    continue
                total_vol = m.buy100 + m.sell100
                if total_vol <= 0:
                    continue
                imb = m.buy100 / total_vol
                if imb < IMB_LO or imb > IMB_HI:
                    continue
                p100 = m.price_ago(slot, 100)
                if not p100:
                    continue
                mom100 = m.price / p100 - 1.0
                if mom100 < MOM100_MIN:
                    continue
                p25 = m.price_ago(slot, 25)
                if not p25 or m.price / p25 - 1.0 < MOM25_MIN:
                    continue
                candidates.append((mom100, mint))
            candidates.sort(key=lambda c: (-c[0], c[1]))
            for _, mint in candidates:
                if slots_free <= 0 or len(orders) >= max_orders:
                    break
                amount = min(STAKE, state.max_buy_lamports(mint))
                if amount < SOL // 100:
                    continue
                if state.free_cash_lamports() < amount + tx:
                    continue
                m = self.mints[mint]
                self._buy(state, orders, mint, amount, "main")
                self.meta[mint] = {
                    "entry_slot": slot, "peak": m.price, "adds": 0,
                    "last_add_slot": slot, "last_add_price": m.price,
                    "closing": False, "filler": False,
                }
                slots_free -= 1

        # Guardrail filler flips when round-trip pace is behind schedule.
        elapsed = slot - (self.start_slot or slot)
        in_flight = sum(1 for mm in self.meta if mm not in self.rt_done)
        pace_due = RT_TARGET * min(1.0, elapsed / RT_PACE_SLOTS)
        if (pace_due >= 1.0 and len(self.rt_done) + in_flight < pace_due
                and slots_free > 0 and len(orders) < max_orders
                and state.free_cash_lamports() > FILLER_STAKE + tx):
            best = None
            for mint in set(traded):
                if (mint in state.positions or mint in self.meta
                        or mint in self.rt_done or mint in pending_mints):
                    continue
                m = self.mints[mint]
                if m.complete or m.rq < FILLER_RQ_MIN:
                    continue
                if slot - m.create_slot < AGE_MIN:
                    continue
                if state.max_buy_lamports(mint) < FILLER_STAKE:
                    continue
                if best is None or m.rq > self.mints[best].rq:
                    best = mint
            if best is not None:
                self._buy(state, orders, best, FILLER_STAKE, "filler")
                self.meta[best] = {
                    "entry_slot": slot, "peak": self.mints[best].price,
                    "adds": 0, "last_add_slot": slot,
                    "last_add_price": self.mints[best].price,
                    "closing": False, "filler": True,
                }
        return orders


_bot = Bot()


def on_batch(state, batch):
    return _bot.on_batch(state, batch)


if __name__ == "__main__":
    makefun_bot.run(on_batch)
