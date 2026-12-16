# SPDX-License-Identifier: MIT
"""Approximate fold backtest of main.py's strategy on a kit dev dataset.

Usage: python3 tools/backtest.py <kit-dir>
Splits the 24h dev window into four 6h folds (only coins created inside a
fold are tradable, as in the final window) and reports net PnL in SOL.
Execution: orders fill 2 slots after decision at the then-latest price,
1.25% curve fees per side, 0.000105 SOL tx fee, own-impact approximated
by shifting the curve price with net flow. Filler flips are not simulated
(they cost ~0.0006 SOL each and only top up the round-trip guardrail).
"""
import collections
import gzip
import json
import os
import sys

FOLD_SLOTS = 100_800  # ~6h at the dev window's slot rate


def load_events(kit):
    mints, events = {}, []
    parts = sorted(os.listdir(os.path.join(kit, "dataset", "events")))
    for part in parts:
        with gzip.open(os.path.join(kit, "dataset", "events", part), "rt") as fh:
            for line in fh:
                e = json.loads(line)
                mint = e["mint"]
                if e["event"] == "CreateEvent":
                    mints[mint] = e["creator"]
                    events.append((e["slot"], mint, "create", True, 0,
                                   30e9 / 1.073e15, 0, 30.0, e["creator"]))
                elif mint in mints and e["event"] == "TradeEvent":
                    events.append((e["slot"], mint, "trade", e["is_buy"],
                                   int(e["quote_amount"]) / 1e9,
                                   int(e["virtual_quote_reserves"]) / int(e["virtual_token_reserves"]),
                                   int(e["real_quote_reserves"]) / 1e9,
                                   int(e["virtual_quote_reserves"]) / 1e9, e["user"]))
                elif mint in mints and e["event"] == "CompleteEvent":
                    events.append((e["slot"], mint, "complete", False, 0, 0, 0, 0, ""))
    events.sort(key=lambda x: x[0])
    return mints, events


def simulate(mints, events, lo, hi):
    cash, pos, pending, state, cooldown = 10.0, {}, [], {}, {}
    rt = set()
    buy_amt = {}

    def adj(st):
        if st["offset"] == 0:
            return st["price"]
        vq = max(st["vq"], 1.0)
        return st["price"] * ((vq + st["offset"]) / vq) ** 2

    def resolve(slot):
        nonlocal cash
        keep = []
        for fill_slot, side, mint, amt, dec_price in pending:
            if fill_slot > slot:
                keep.append((fill_slot, side, mint, amt, dec_price))
                continue
            st = state.get(mint)
            if st is None or st["complete"]:
                continue
            price = adj(st)
            if side == "buy":
                if price > dec_price * 1.08:
                    continue
                if mint not in pos and len(pos) >= 5:
                    continue
                if cash < amt + 0.000105:
                    continue
                cash -= amt + 0.000105
                st["offset"] += amt * 0.9875
                if mint in pos:
                    q = pos[mint]
                    q["tokens"] += amt * 0.9875 / price
                    q["cost"] += amt
                    q["adds"] += 1
                    q["last_add_slot"] = slot
                    q["last_add_price"] = price
                else:
                    buy_amt[mint] = amt
                    pos[mint] = dict(tokens=amt * 0.9875 / price, cost=amt,
                                     entry_slot=slot, peak=price, adds=0,
                                     last_add_slot=slot, last_add_price=price,
                                     closing=False)
            else:
                q = pos.get(mint)
                if not q:
                    continue
                gross = q["tokens"] * price
                cash += gross * 0.9875 - 0.000105
                st["offset"] -= gross
                if buy_amt.get(mint, 0) >= 0.01:
                    rt.add(mint)
                del pos[mint]
        pending[:] = keep

    i, n = 0, len(events)
    while i < n and events[i][0] < lo:
        i += 1
    while i < n and events[i][0] < hi:
        slot = events[i][0]
        traded = []
        while i < n and events[i][0] == slot:
            _, mint, kind, is_buy, q_sol, price, rq, vq, user = events[i]
            i += 1
            if kind == "create":
                state[mint] = dict(create=slot, price=price, rq=0, vq=30.0, peak=price,
                                   hist=collections.deque(), vol=collections.deque(),
                                   b100=0.0, s100=0.0, n100=0, complete=False,
                                   offset=0.0, dev_sold=False)
            elif mint in state:
                st = state[mint]
                if kind == "complete":
                    st["complete"] = True
                    if mint in pos:
                        q = pos.pop(mint)
                        cash += q["tokens"] * adj(st) * 0.9875 - 0.000105
                        if buy_amt.get(mint, 0) >= 0.01:
                            rt.add(mint)
                    continue
                st.update(price=price, rq=rq, vq=vq)
                st["peak"] = max(st["peak"], price)
                st["hist"].append((slot, price))
                while st["hist"] and st["hist"][0][0] < slot - 320:
                    st["hist"].popleft()
                st["vol"].append((slot, is_buy, q_sol))
                st["n100"] += 1
                if is_buy:
                    st["b100"] += q_sol
                else:
                    st["s100"] += q_sol
                    if user == mints[mint]:
                        st["dev_sold"] = True
                while st["vol"] and st["vol"][0][0] < slot - 100:
                    _, ib, qq = st["vol"].popleft()
                    st["n100"] -= 1
                    if ib:
                        st["b100"] -= qq
                    else:
                        st["s100"] -= qq
                traded.append(mint)
        resolve(slot)
        orders = 0
        for mint in list(pos):
            st, q = state[mint], pos[mint]
            if q["closing"]:
                continue
            price = adj(st)
            q["peak"] = max(q["peak"], price)
            avg = q["cost"] * 0.9875 / q["tokens"]
            ret = price / avg - 1
            if (ret <= -0.22 or slot - q["entry_slot"] >= 2000
                    or (q["peak"] / avg - 1 >= 0.30 and price <= q["peak"] * 0.75)):
                pending.append((slot + 2, "sell", mint, 1.0, price))
                q["closing"] = True
                cooldown[mint] = slot + 1500
                orders += 1
            elif (q["adds"] < 16 and slot - q["last_add_slot"] >= 10
                    and price >= q["last_add_price"] * 1.07 and q["cost"] < 3.0):
                amt = min(0.55, 0.01 * st["rq"], 3.0 - q["cost"])
                if amt >= 0.02 and cash > amt + 0.01:
                    pending.append((slot + 2, "buy", mint, amt, price))
                    q["last_add_slot"] = slot
                    orders += 1
        open_count = sum(1 for q in pos.values() if not q["closing"]) + \
            sum(1 for o in pending if o[1] == "buy")
        if open_count < 5:
            cand = []
            for mint in set(traded):
                if mint in pos or slot < cooldown.get(mint, 0):
                    continue
                st = state[mint]
                if st["complete"] or st["dev_sold"] or st["rq"] < 6:
                    continue
                age = slot - st["create"]
                if age < 100 or age > 9000 or st["price"] / st["peak"] < 0.85:
                    continue
                if st["n100"] < 18:
                    continue
                tot = st["b100"] + st["s100"]
                if tot <= 0 or not 0.38 <= st["b100"] / tot <= 0.92:
                    continue
                def price_ago(back):
                    found = None
                    for s_, p_ in st["hist"]:
                        if s_ <= slot - back:
                            found = p_
                        else:
                            break
                    return found
                p100, p25 = price_ago(100), price_ago(25)
                if not p100 or not p25:
                    continue
                mom100 = st["price"] / p100 - 1
                if mom100 < 0.60 or st["price"] / p25 - 1 < 0:
                    continue
                cand.append((mom100, mint))
            cand.sort(reverse=True)
            for _, mint in cand:
                if open_count >= 5:
                    break
                amt = min(0.22, 0.01 * state[mint]["rq"])
                if amt < 0.01 or cash < amt + 0.01:
                    continue
                pending.append((slot + 2, "buy", mint, amt, adj(state[mint])))
                open_count += 1
    for mint, q in list(pos.items()):
        if not q["closing"]:
            cash += q["tokens"] * adj(state[mint]) * 0.9875 - 0.000105
    return cash - 10.0, len(rt)


def main():
    kit = sys.argv[1] if len(sys.argv) > 1 else "."
    mints, events = load_events(kit)
    start = events[0][0]
    total = 0.0
    for fold in range(4):
        lo = start + fold * FOLD_SLOTS
        pnl, rt = simulate(mints, events, lo, lo + FOLD_SLOTS)
        total += pnl
        print(f"fold {fold}: net_pnl {pnl:+.3f} SOL, main round trips {rt}")
    pnl, rt = simulate(mints, events, start, start + 10**9)
    print(f"full 24h: net_pnl {pnl:+.3f} SOL, main round trips {rt}")
    print(f"sum of folds: {total:+.3f} SOL")


if __name__ == "__main__":
    main()
