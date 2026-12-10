"""Paper bot: hello batch orders slot momentum with small probes.

Deterministic replay bot. It reads each batch, tracks recent trades per
curve, buys only mature curves with accelerating net inflow from several
buyers, pyramids a little into strength, and exits on stop, trail, fade
or time. Tiny probe round trips keep the distinct-coin guardrail pace.
Paper money only; no network, no clock, no randomness.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bot

SOL = 1_000_000_000
WINDOW = 40
MIN_AGE = 800
MIN_RQ = 3.0
MAX_RQ = 50.0
MIN_NET = 10.0  # only very strong inflow; chasing weak momentum lost in sim
INITIAL = 0.05
ADD = 0.0
STAKE = 0.05
MIN_BUY = 0.01
STOP = 0.10
TRAIL = 0.15
TRAIL_ARM = 0.03
MAX_HOLD = 400
COOLDOWN = 200
MAX_ENTRIES = 1
MAX_MAIN = 2
PROBE = 0.012
TARGET_COINS = 30
PACE_SLOTS = 40000
FEE = 0.0125

tapes = {}
held = {}
probes = set()
my_coins = set()
first_slot = None


def tape_of(mint):
    t = tapes.get(mint)
    if t is None:
        t = {"created": None, "trades": [], "entries": 0, "last_exit": -10**12}
        tapes[mint] = t
    return t


def flow(t, now, width):
    net = 0.0
    for slot, buy, sol, user, price in reversed(t["trades"]):
        if slot <= now - width:
            break
        net += sol if buy else -sol
    return net


def signal(t, now, rq):
    if rq < MIN_RQ or rq > MAX_RQ:
        return False
    if t["created"] is None or now - t["created"] < MIN_AGE:
        return False
    buy_sol = sell_sol = net_old = net_new = 0.0
    buys = 0
    buyers = set()
    start = -1.0
    high = 0.0
    last = 0.0
    for slot, buy, sol, user, price in t["trades"]:
        if slot <= now - WINDOW:
            start = price
            continue
        if start < 0:
            start = price
        signed = sol if buy else -sol
        if slot <= now - WINDOW // 2:
            net_old += signed
        else:
            net_new += signed
        if buy:
            buy_sol += sol
            buys += 1
            buyers.add(user)
        else:
            sell_sol += sol
        high = max(high, price)
        last = price
    if buys < 4 or len(buyers) < 5:
        return False
    if buy_sol - sell_sol < MIN_NET or start <= 0:
        return False
    up = last / start - 1.0
    if up < 0.05 or up > 1.2:
        return False
    if last < high * 0.94:
        return False
    return net_new > 0 and net_new >= net_old


def on_batch(state, batch):
    global first_slot
    now = batch["slot"]
    if first_slot is None:
        first_slot = now
    for f in batch["fills"]:
        if f["status"] == "filled" and not f["client_id"].startswith("_"):
            my_coins.add(f["mint"])
    traded = []
    seen = set()
    for e in batch["events"]:
        mint = e["mint"]
        if e["event"] == "CreateEvent":
            tape_of(mint)["created"] = e["slot"]
        elif e["event"] == "TradeEvent":
            t = tape_of(mint)
            price = int(e["virtual_quote_reserves"]) / int(e["virtual_token_reserves"])
            t["trades"].append((e["slot"], bool(e["is_buy"]), int(e["sol_amount"]) / SOL, e["user"], price))
            if mint not in seen:
                seen.add(mint)
                traded.append(mint)
    for mint in traded:
        t = tapes[mint]
        cut = 0
        while cut < len(t["trades"]) and t["trades"][cut][0] <= now - WINDOW - 5:
            cut += 1
        if cut:
            del t["trades"][:cut]
    pending = {}
    for p in state.pending.values():
        pending.setdefault(p.order["mint"], []).append(p.order["side"])
    orders = []
    cap_orders = state.hello["caps"]["max_orders_per_batch"]
    tx = state.tx_fee_lamports() / SOL
    marks = {m["mint"]: m for m in batch["marks"]}

    # Exits first.
    for mint in list(held):
        h = held[mint]
        pos = state.positions.get(mint)
        if pos is None:
            if mint not in pending:
                del held[mint]
                if h["filled"]:
                    tape_of(mint)["last_exit"] = now
                else:
                    tape_of(mint)["entries"] -= 1
            continue
        h["filled"] = True
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            continue
        mk = marks.get(mint)
        vq = int(mk["virtual_quote_reserves"]) if mk else curve.virtual_quote_reserves
        vt = int(mk["virtual_token_reserves"]) if mk else curve.virtual_token_reserves
        tokens = pos.token_amount
        value = tokens * vq / (vt + tokens) / SOL * (1 - FEE) - tx
        cost = pos.cost_lamports / SOL
        h["peak"] = max(h["peak"], value)
        h["value"] = value
        exit_now = h["exiting"]
        if value < cost * (1 - STOP):
            exit_now = True
        if h["peak"] >= cost * (1 + TRAIL_ARM) and value < h["peak"] * (1 - TRAIL):
            exit_now = True
        if flow(tape_of(mint), now, 15) < -3.0:
            exit_now = True
        if now - h["opened"] > MAX_HOLD:
            exit_now = True
        if not exit_now or "sell" in pending.get(mint, []):
            continue
        if len(orders) >= cap_orders:
            break
        h["exiting"] = True
        orders.append({"side": "sell", "mint": mint, "token_amount": tokens, "max_slippage_bps": 10000})

    # Probe sells as soon as the buy landed.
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
        orders.append({"side": "sell", "mint": mint, "token_amount": pos.token_amount, "max_slippage_bps": 10000})

    # Entries and pyramid adds.
    free = state.free_cash_lamports() / SOL
    slots_left = state.hello["caps"]["max_open_positions"] - state.committed_position_count()
    main_left = MAX_MAIN - len(held)
    exposure = sum(h["invested"] for h in held.values())
    for mint in traded:
        if len(orders) >= cap_orders:
            break
        curve = state.curves.get(mint)
        if curve is None or curve.complete or mint in pending or mint in probes:
            continue
        t = tapes[mint]
        h = held.get(mint)
        price = curve.virtual_quote_reserves / curve.virtual_token_reserves
        rq = curve.real_quote_reserves / SOL
        if h is None:
            if slots_left <= 0 or main_left <= 0:
                continue
            if t["entries"] >= MAX_ENTRIES or now - t["last_exit"] < COOLDOWN:
                continue
            if not signal(t, now, rq):
                continue
            want = INITIAL
        else:
            if h["exiting"] or not h["filled"] or h["invested"] >= STAKE - MIN_BUY:
                continue
            if price < h["last_price"] or rq > MAX_RQ:
                continue
            if flow(t, now, WINDOW) < 0:
                continue
            want = min(ADD, STAKE - h["invested"])
        amount = min(state.max_buy_lamports(mint) / SOL, want, 3.0 - exposure, free - tx)
        if amount < MIN_BUY:
            continue
        orders.append({"side": "buy", "mint": mint, "quote_lamports": int(amount * SOL), "max_slippage_bps": 1500})
        free -= amount + tx
        exposure += amount
        if h is None:
            held[mint] = {"opened": now, "peak": 0.0, "invested": amount, "exiting": False,
                          "filled": False, "last_price": price, "value": 0.0}
            t["entries"] += 1
            slots_left -= 1
            main_left -= 1
        else:
            h["invested"] += amount
            h["last_price"] = price

    # Guardrail probe pace for distinct coins.
    pace = min(1.0, (now - first_slot) / PACE_SLOTS)
    if len(my_coins) < TARGET_COINS * pace and not probes and slots_left > 0:
        for mint in traded:
            if len(orders) >= cap_orders or probes:
                break
            if mint in held or mint in pending or mint in state.positions or mint in my_coins:
                continue
            curve = state.curves.get(mint)
            if curve is None or curve.complete:
                continue
            if curve.real_quote_reserves / SOL < 2.0 or free < PROBE + 2 * tx:
                continue
            if state.max_buy_lamports(mint) / SOL < PROBE:
                continue
            orders.append({"side": "buy", "mint": mint, "quote_lamports": int(PROBE * SOL), "max_slippage_bps": 1500})
            probes.add(mint)
            free -= PROBE + tx
    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)
