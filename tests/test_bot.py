# SPDX-License-Identifier: MIT
"""Offline unit tests: drive Bot.on_batch with synthetic batches via the SDK shim."""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "vendor"))

import makefun_bot  # noqa: E402
import main  # noqa: E402

SOL = 1_000_000_000
A = "A" * 32
B = "B" * 32
CREATOR = "C" * 32
BUYER = "D" * 32

HELLO = {
    "type": "hello", "protocol": "agent-fun/replay/v2", "seed": "1",
    "universe": {"program": makefun_bot.PUMP_PROGRAM_ID, "quote": "SOL",
                 "mayhem": "excluded", "exclude_cashback": True,
                 "sample": {"hash": "sha256", "modulus": 1, "residue": 0}},
    "capital": {"lamports": str(10 * SOL)},
    "caps": {"max_open_positions": 5, "max_order_bps_of_real_reserve": 100,
             "max_orders_per_batch": 16, "shorts": False, "leverage": False},
    "latency_slots": 2,
    "fees": {"protocol_bps_fallback": 95, "creator_bps_fallback": 30,
             "base_fee_lamports": "5000", "priority_fee_lamports": "100000",
             "failed_tx_bps": 200},
}


def create(mint, slot):
    return {"event": "CreateEvent", "mint": mint, "slot": slot, "creator": CREATOR,
            "virtual_quote_reserves": str(30 * SOL),
            "virtual_token_reserves": str(1_073_000_000_000_000),
            "real_token_reserves": str(793_100_000_000_000)}


def trade(mint, slot, vq_sol, rq_sol, is_buy=True, user=BUYER):
    # price proportional to vq^2 roughly; keep vt = 30*1.073e15/vq for a curve-like path
    vt = int(30 * 1_073_000_000_000_000 / vq_sol)
    return {"event": "TradeEvent", "mint": mint, "slot": slot, "is_buy": is_buy,
            "user": user, "quote_amount": str(SOL // 2),
            "virtual_quote_reserves": str(int(vq_sol * SOL)),
            "virtual_token_reserves": str(vt),
            "real_quote_reserves": str(int(rq_sol * SOL)),
            "real_token_reserves": str(vt - 279_900_000_000_000)}


def batch(seq, slot, events, positions=(), fills=()):
    return {"type": "batch", "seq": seq, "slot": slot, "events": events,
            "marks": [], "fills": list(fills),
            "account": {"cash_lamports": str(10 * SOL),
                        "positions": [{"mint": m, "token_amount": str(t),
                                       "cost_lamports": str(c)} for m, t, c in positions]}}


def drive(bot, state, b):
    state.apply_batch(b)
    orders = bot.on_batch(state, b)
    state.record_orders(state.to_orders(orders))
    return orders


def test_breakout_entry_and_pyramid_and_stop():
    bot = main.Bot()
    state = makefun_bot.BotState(HELLO)
    seq = 0
    # create + flat trades for 100 slots, then a sharp rise
    orders = drive(bot, state, batch(seq, 1000, [create(A, 1000)])); seq += 1
    assert orders == []
    for i in range(20):
        slot = 1005 + i * 5
        drive(bot, state, batch(seq, slot, [trade(A, slot, 30.5, 1.0)])); seq += 1
    # breakout: vq 30.5 -> 40 (price x(40/30.5)^2 = 1.72), rq 12 SOL, heavy volume
    orders = []
    for i in range(20):
        slot = 1110 + i
        orders = drive(bot, state, batch(seq, slot,
                       [trade(A, slot, 40.0, 12.0, is_buy=(i % 2 == 0))]))
        seq += 1
        if orders:
            break
    assert orders and orders[0]["side"] == "buy" and orders[0]["mint"] == A, orders
    assert orders[0]["quote_lamports"] == min(main.STAKE, 12 * SOL // 100)
    # simulate the fill: position appears; price rises another 10% -> add order
    tokens = 5_000_000_000_000
    fill = {"client_id": orders[0]["client_id"], "mint": A, "side": "buy",
            "status": "filled", "reason": None, "decided_slot": slot, "slot": slot + 2,
            "quote_lamports": str(orders[0]["quote_lamports"]),
            "token_amount": str(tokens), "fee_lamports": "0",
            "tx_fee_lamports": "105000", "fee_fallback": False}
    orders2 = drive(bot, state, batch(seq, slot + 15,
                    [trade(A, slot + 15, 42.0, 14.0)],
                    positions=[(A, tokens, 12 * SOL // 100)], fills=[fill])); seq += 1
    assert any(o["side"] == "buy" for o in orders2), orders2
    # crash below stop -> sell all
    orders3 = drive(bot, state, batch(seq, slot + 30,
                    [trade(A, slot + 30, 33.0, 5.0)],
                    positions=[(A, tokens, 12 * SOL // 100)])); seq += 1
    assert any(o["side"] == "sell" and o["token_amount"] == tokens for o in orders3), orders3


def test_no_entry_when_dev_sold():
    bot = main.Bot()
    state = makefun_bot.BotState(HELLO)
    seq = 0
    drive(bot, state, batch(seq, 1000, [create(B, 1000)])); seq += 1
    for i in range(20):
        slot = 1005 + i * 5
        drive(bot, state, batch(seq, slot, [trade(B, slot, 30.5, 1.0)])); seq += 1
    # creator sells, then breakout: must not enter
    drive(bot, state, batch(seq, 1105, [trade(B, 1105, 30.4, 1.0, is_buy=False, user=CREATOR)])); seq += 1
    seen = []
    for i in range(20):
        slot = 1110 + i
        seen += drive(bot, state, batch(seq, slot,
                      [trade(B, slot, 40.0, 12.0, is_buy=(i % 2 == 0))]))
        seq += 1
    assert not any(o["side"] == "buy" and o["mint"] == B for o in seen), seen


def test_filler_flip_when_behind_pace():
    bot = main.Bot()
    state = makefun_bot.BotState(HELLO)
    seq = 0
    drive(bot, state, batch(seq, 1000, [create(A, 1000)])); seq += 1
    # jump far ahead: pace due, liquid coin, no main signal -> filler buy
    orders = drive(bot, state, batch(seq, 40000, [trade(A, 40000, 35.0, 8.0)])); seq += 1
    assert orders and orders[0]["quote_lamports"] == main.FILLER_STAKE, orders
    # position appears -> immediate sell
    tokens = 400_000_000_000
    orders2 = drive(bot, state, batch(seq, 40005, [trade(A, 40005, 35.0, 8.0)],
                    positions=[(A, tokens, main.FILLER_STAKE)])); seq += 1
    assert any(o["side"] == "sell" for o in orders2), orders2


if __name__ == "__main__":
    test_breakout_entry_and_pyramid_and_stop()
    test_no_entry_when_dev_sold()
    test_filler_flip_when_behind_pace()
    print("all tests passed")
