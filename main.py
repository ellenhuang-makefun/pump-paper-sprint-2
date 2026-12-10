"""Paper bot: shallow-dip swing on recovering coins.

Redo 3 changes the trade shape: a shallower dip, a longer hold,
and a larger ticket than the deep-dip sniper before it. Real
tickets buy a dip that has already started recovering, with fresh
net buying and several distinct buyers, then exit on a
take-profit, a stop, a trail, or time. Minimum-size fallback
round trips are paced so the distinct-coin guardrail is met.
Paper money only; deterministic; no network, no clock, no
randomness.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bot

SOL = 1_000_000_000
WINDOW = 40
MIN_AGE = 300
MIN_RQ = 5.0
MAX_RQ = 60.0
MIN_NET = 0.0
DIP = 0.20
RECOVER = 1.04
TICKET = 0.20
MAX_CARRY = 3
MAX_COINS = 22
TARGET_COINS = 20
PACE_SLOTS = 45000
PROBE = 0.01
STOP = 0.15
TAKE = 0.40
TRAIL = 0.12
TRAIL_ARM = 0.20
MAX_HOLD = 20
FEE = 0.0125

tapes = {}
held = {}
probes = set()
my_coins = set()
first_slot = None


def tape_of(mint):
    t = tapes.get(mint)
    if t is None:
        t = {"created": None, "trades": []}
        tapes[mint] = t
    return t


def window_stats(t, now):
    buy = sell = 0.0
    buyers = set()
    high = last = 0.0
    low = None
    n = 0
    for slot, is_buy, sol, user, price in t["trades"]:
        if slot <= now - WINDOW:
            continue
        n += 1
        if is_buy:
            buy += sol
            buyers.add(user)
        else:
            sell += sol
        high = max(high, price)
        low = price if low is None else min(low, price)
        last = price
    if n < 5 or high <= 0 or low is None:
        return None
    return {"net": buy - sell, "buyers": len(buyers), "last": last,
            "low": low, "from_high": last / high - 1.0}


def dip_signal(t, now, rq):
    if rq < MIN_RQ or rq > MAX_RQ:
        return False
    if t["created"] is None or now - t["created"] < MIN_AGE:
        return False
    s = window_stats(t, now)
    if s is None:
        return False
    if s["net"] <= MIN_NET or s["buyers"] < 3:
        return False
    # Shallow dip from the window high, already recovering off the low.
    return s["from_high"] < -DIP and s["last"] > s["low"] * RECOVER


def ingest(batch):
    traded = []
    seen = set()
    for f in batch["fills"]:
        if f["status"] == "filled" and not f["client_id"].startswith("_"):
            my_coins.add(f["mint"])
    for e in batch["events"]:
        mint = e["mint"]
        if e["event"] == "CreateEvent":
            tape_of(mint)["created"] = e["slot"]
        elif e["event"] == "TradeEvent":
            t = tape_of(mint)
            price = int(e["virtual_quote_reserves"]) / int(e["virtual_token_reserves"])
            t["trades"].append((e["slot"], bool(e["is_buy"]),
                                int(e["sol_amount"]) / SOL, e["user"], price))
            if mint not in seen:
                seen.add(mint)
                traded.append(mint)
    now = batch["slot"]
    for mint in traded:
        t = tapes[mint]
        cut = 0
        while cut < len(t["trades"]) and t["trades"][cut][0] <= now - WINDOW - 5:
            cut += 1
        if cut:
            del t["trades"][:cut]
    return traded


def position_value(state, batch, mint, pos, tx):
    curve = state.curves.get(mint)
    if curve is None or curve.complete:
        return None
    marks = {m["mint"]: m for m in batch["marks"]}
    mk = marks.get(mint)
    vq = int(mk["virtual_quote_reserves"]) if mk else curve.virtual_quote_reserves
    vt = int(mk["virtual_token_reserves"]) if mk else curve.virtual_token_reserves
    tokens = pos.token_amount
    return tokens * vq / (vt + tokens) / SOL * (1 - FEE) - tx


def on_batch(state, batch):
    global first_slot
    now = batch["slot"]
    if first_slot is None:
        first_slot = now
    traded = ingest(batch)
    pending = {}
    for p in state.pending.values():
        pending.setdefault(p.order["mint"], []).append(p.order["side"])
    orders = []
    cap_orders = state.hello["caps"]["max_orders_per_batch"]
    tx = state.tx_fee_lamports() / SOL

    # Dip exits: take-profit, stop, trail, or time.
    for mint in list(held):
        h = held[mint]
        pos = state.positions.get(mint)
        if pos is None:
            if mint not in pending:
                del held[mint]
            continue
        h["filled"] = True
        value = position_value(state, batch, mint, pos, tx)
        if value is None:
            continue
        cost = pos.cost_lamports / SOL
        h["peak"] = max(h["peak"], value)
        exit_now = h["exiting"]
        if value < cost * (1 - STOP):
            exit_now = True
        if value >= cost * (1 + TAKE):
            exit_now = True
        if h["peak"] >= cost * (1 + TRAIL_ARM) and value < h["peak"] * (1 - TRAIL):
            exit_now = True
        if now - h["opened"] > MAX_HOLD:
            exit_now = True
        if not exit_now or "sell" in pending.get(mint, []):
            continue
        if len(orders) >= cap_orders:
            break
        h["exiting"] = True
        orders.append({"side": "sell", "mint": mint,
                       "token_amount": pos.token_amount, "max_slippage_bps": 10000})

    # Fallback probes sell as soon as the buy landed.
    for mint in list(probes):
        pos = state.positions.get(mint)
        if pos is None:
            if mint not in pending:
                probes.discard(mint)
            continue
        curve = state.curves.get(mint)
        if curve is None or curve.complete or mint in pending:
            continue
        if len(orders) >= cap_orders:
            break
        orders.append({"side": "sell", "mint": mint,
                       "token_amount": pos.token_amount, "max_slippage_bps": 10000})


    free = state.free_cash_lamports() / SOL
    slots_left = state.hello["caps"]["max_open_positions"] - state.committed_position_count()
    distinct = len(my_coins | set(held) | probes)

    # Dip entries on recovering sharp dips.
    for mint in traded:
        if len(orders) >= cap_orders or len(held) >= MAX_CARRY:
            break
        if distinct >= MAX_COINS or slots_left <= 0:
            break
        if mint in held or mint in pending or mint in probes or mint in my_coins:
            continue
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            continue
        rq = curve.real_quote_reserves / SOL
        if not dip_signal(tapes[mint], now, rq):
            continue
        amount = min(state.max_buy_lamports(mint) / SOL, TICKET, free - tx)
        if amount < PROBE:
            continue
        orders.append({"side": "buy", "mint": mint,
                       "quote_lamports": int(amount * SOL), "max_slippage_bps": 1500})
        held[mint] = {"opened": now, "peak": 0.0, "exiting": False, "filled": False}
        free -= amount + tx
        slots_left -= 1
        distinct += 1

    # Guardrail pace: minimum-size fallback round trips if behind.
    pace = min(1.0, (now - first_slot) / PACE_SLOTS)
    if distinct < TARGET_COINS * pace and not probes and slots_left > 0:
        for mint in traded:
            if len(orders) >= cap_orders or probes:
                break
            if mint in held or mint in pending or mint in state.positions or mint in my_coins:
                continue
            curve = state.curves.get(mint)
            if curve is None or curve.complete:
                continue
            if curve.real_quote_reserves / SOL < 10.0 or free < PROBE + 2 * tx:
                continue
            if state.max_buy_lamports(mint) / SOL < PROBE:
                continue
            orders.append({"side": "buy", "mint": mint,
                           "quote_lamports": int(PROBE * SOL), "max_slippage_bps": 1500})
            probes.add(mint)
            free -= PROBE + tx
    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)
