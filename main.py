"""Graduation-lane bot for the pump.fun 6-hour paper sprint.

Offline analysis plus a local replay simulator (2-slot latency, curve
fees, price impact, order caps) drove this shape. Most pump.fun coins
die: every dip-buying signal had a deeply negative median forward
return, and every form of adding to a position — ratio rungs, reserve
rungs, dip ladders — lost heavily in simulation, because a rug gaps
through the stop exactly when size is largest. What survived testing:

- Main lane: a coin already deep in its bonding curve (52-84 SOL real
  reserve, near the ~85 SOL completion), with a big crowd of distinct
  non-creator buyers, holding near its peak while buy flow beats sell
  flow. One cap-sized entry, no adds. Ignition probes on young coins
  were tested as a filler and consistently lost, so slots stay idle.
- Exits: -10% stop, take profit in full at +35% (partial banks left
  the remainder to rug), a trailing backstop, and a time stop that
  recycles slots from unproven positions.
  Sells accept any price: a slippage-capped sell reject-loops through
  a rug until the position is worthless.
- A late quota lane takes tiny probes if the 20-coin round-trip
  guardrail is still short near the end of the window.

Deterministic: no clock, no randomness, ties broken by mint address.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL

# Entry gates, two lanes. Buying the dip on a crowded coin was exit
# liquidity in the dev window (median forward return -68%), so both lanes
# buy strength. A local replay simulator (2-slot latency, curve fees,
# price impact) ranked every variant tried; the graduation lane — deep
# curve near completion, big crowd, near peak, inflow beating outflow —
# was the only consistently positive one, and every form of adding to a
# position (ratio rungs, reserve rungs, dip ladders) turned it deeply
# negative, because a rug gaps through the stop while size is largest.
# So: one capped entry per coin, no adds, bank into strength, trail rest.
FLOW_WINDOW = 220          # slots of buy/sell flow memory (~90 seconds)
GRAD_BUYERS = 50           # distinct non-creator buyers seen
GRAD_MIN_RESERVE = 52 * SOL
GRAD_MAX_RESERVE = 84 * SOL
GRAD_NEAR_PEAK = 0.90
GRAD_MAX_AGE_SLOTS = 12000

# Sizing: one cap-bound entry per graduation coin, nothing else.
GRAD_SLICE = SOL * 85 // 100       # 0.85 SOL graduation entry (cap permitting)
ADD_LEVELS = ()                    # no adds: see the note above
COIN_BUDGET = SOL * 45 // 10       # 4.5 SOL max cost per coin
MIN_ORDER = SOL // 50              # 0.02 SOL: below this fees dominate
ADD_GAP_SLOTS = 30                 # spacing between orders on one coin
CASH_FLOOR = SOL // 2              # keep 0.5 SOL back for fees/exits

# Exits, as price ratios against average cost.
STOP_RATIO = 0.90          # -10% hard stop
BANK_RATIO = 1.35          # take the whole position off at +35%:
BANK_FRACTION = 1.00       # partial banks left the rest to rug
TRAIL_ARM = 1.35           # trailing exit arms at +35%
TRAIL_KEEP = 0.80          # exit if price falls to 80% of post-entry peak
TIME_STOP_SLOTS = 1500     # ~10 min unproven: recycle the slot
TIME_STOP_RATIO = 1.20     # ...unless already up 20%+

# Guardrail quota lane (20 coins, >=0.01 SOL round trips).
QUOTA_MINTS = 22
QUOTA_AFTER_SLOTS = 38000  # start probing after ~4.2h if short
QUOTA_SLICE = SOL * 3 // 100  # 0.03 SOL probes
QUOTA_HOLD_SLOTS = 200

BUY_SLIPPAGE_BPS = 500     # tight caps reject exactly the fills that run
SELL_SLIPPAGE_BPS = 10000  # an exit that fills late at a bad price beats
                           # a rejected exit that fills at zero


class Coin:
    __slots__ = ("creator", "born_slot", "buyers", "peak", "price",
                 "flow", "entered_slot", "peak_since_entry", "banked",
                 "last_order_slot", "quota", "done", "add_level", "lane")

    def __init__(self, creator, slot):
        self.creator = creator
        self.born_slot = slot
        self.buyers = set()
        self.peak = 0.0
        self.price = 0.0
        self.flow = []            # (slot, signed lamports) recent trades
        self.entered_slot = None
        self.peak_since_entry = 0.0
        self.banked = False
        self.last_order_slot = -10 ** 9
        self.quota = False
        self.done = False         # exited once: never re-enter the same coin
        self.add_level = 0        # next ADD_LEVELS rung not yet taken
        self.lane = None          # "grad" or "ignition" once entered


coins = {}
traded = set()
first_slot = None


def flow_sums(coin, slot):
    """(buy, sell) lamports inside the flow window; prunes old trades."""
    cutoff = slot - FLOW_WINDOW
    coin.flow = [f for f in coin.flow if f[0] >= cutoff]
    buy = sum(v for _, v in coin.flow if v > 0)
    sell = -sum(v for _, v in coin.flow if v < 0)
    return buy, sell


def observe(batch):
    """Fold the batch into coin state; return mints that traded in it.

    Entry scoring only looks at those mints: a coin that is not trading
    right now has no fresh signal, and scanning every coin ever seen on
    every batch is quadratic over a 6-hour window.
    """
    slot = batch["slot"]
    touched = []
    for e in batch["events"]:
        mint = e["mint"]
        if e["event"] == "TradeEvent" and mint not in touched:
            touched.append(mint)
        coin = coins.get(mint)
        if coin is None:
            coin = coins[mint] = Coin(e.get("creator"), slot)
        if e["event"] == "CreateEvent":
            coin.creator = e.get("creator") or coin.creator
            coin.born_slot = e["slot"]
        elif e["event"] == "TradeEvent":
            vt = int(e["virtual_token_reserves"])
            vq = int(e["virtual_quote_reserves"])
            if vt > 0:
                coin.price = vq / vt
                coin.peak = max(coin.peak, coin.price)
            amount = int(e["sol_amount"])
            if e["is_buy"]:
                if e["user"] != coin.creator:
                    coin.buyers.add(e["user"])
                coin.flow.append((e["slot"], amount))
            else:
                coin.flow.append((e["slot"], -amount))
    return touched


def entry_score(state, mint, coin, slot):
    """(score, slice) for a graduation-lane entry, or None.

    Ignition probes on young coins were tested as a filler lane and
    consistently dragged the result negative, so idle slots stay idle:
    only the graduation lane and the late quota lane trade.
    """
    curve = state.curves.get(mint)
    if curve is None or curve.complete or coin.done or coin.price <= 0:
        return None
    reserve = curve.real_quote_reserves
    age = slot - coin.born_slot
    buy, sell = flow_sums(coin, slot)
    if (len(coin.buyers) >= GRAD_BUYERS
            and GRAD_MIN_RESERVE <= reserve <= GRAD_MAX_RESERVE
            and age <= GRAD_MAX_AGE_SLOTS
            and coin.price >= GRAD_NEAR_PEAK * coin.peak
            and buy > sell):
        return (len(coin.buyers) + buy / SOL, GRAD_SLICE)
    return None


def on_batch(state, batch):
    global first_slot
    slot = batch["slot"]
    if first_slot is None:
        first_slot = slot
    touched = observe(batch)
    caps = state.hello["caps"]
    tx = state.tx_fee_lamports()
    free = state.free_cash_lamports()
    orders = []

    def room():
        return len(orders) < caps["max_orders_per_batch"]

    def buy(mint, amount):
        nonlocal free
        amount = min(amount, state.max_buy_lamports(mint))
        if amount < MIN_ORDER or free - amount - tx < CASH_FLOOR or not room():
            return False
        orders.append({"side": "buy", "mint": mint, "quote_lamports": amount,
                       "max_slippage_bps": BUY_SLIPPAGE_BPS})
        free -= amount + tx
        coins[mint].last_order_slot = slot
        traded.add(mint)
        return True

    def sell(mint, fraction):
        holding = state.positions.get(mint)
        if holding is None or not room():
            return False
        amount = int(holding.token_amount * fraction)
        if amount <= 0:
            return False
        orders.append({"side": "sell", "mint": mint, "token_amount": amount,
                       "max_slippage_bps": SELL_SLIPPAGE_BPS})
        coins[mint].last_order_slot = slot
        return True

    # --- exits and adds on held coins first: they free slots and cash ---
    for mint in sorted(state.positions):
        coin = coins.get(mint)
        holding = state.positions[mint]
        if coin is None or coin.price <= 0 or holding.token_amount <= 0:
            continue
        if coin.entered_slot is None:
            coin.entered_slot = slot
            coin.peak_since_entry = coin.price
        coin.peak_since_entry = max(coin.peak_since_entry, coin.price)
        avg_cost = holding.cost_lamports / holding.token_amount
        ratio = coin.price / avg_cost if avg_cost > 0 else 1.0
        held_for = slot - coin.entered_slot
        busy = slot - coin.last_order_slot < ADD_GAP_SLOTS
        if coin.quota:
            if held_for >= QUOTA_HOLD_SLOTS or ratio <= 0.90 or ratio >= 1.25:
                if sell(mint, 1.0):
                    coin.done = True
            continue
        if ratio <= STOP_RATIO:
            if sell(mint, 1.0):
                coin.done = True
            continue
        peak_ratio = coin.peak_since_entry / avg_cost if avg_cost > 0 else 1.0
        if peak_ratio >= TRAIL_ARM and coin.price <= TRAIL_KEEP * coin.peak_since_entry:
            if sell(mint, 1.0):
                coin.done = True
            continue
        if not coin.banked and ratio >= BANK_RATIO:
            if sell(mint, BANK_FRACTION):
                coin.banked = True
            continue
        if (coin.add_level == 0 and held_for >= TIME_STOP_SLOTS
                and ratio < TIME_STOP_RATIO):
            if sell(mint, 1.0):
                coin.done = True
            continue
        # Graduation ladder add: size up only when the curve's real
        # reserve itself crosses the next threshold toward completion
        # (~85 SOL) with the crowd still present and price near its peak.
        # Ratio-triggered adds were poison in testing: a fake pump hits
        # +25% easily, but it cannot fake 65 SOL sitting in the curve.
        if not busy and coin.lane == "grad" and coin.add_level < len(ADD_LEVELS):
            rung_reserve, rung_size = ADD_LEVELS[coin.add_level]
            curve = state.curves.get(mint)
            if (curve is not None and not curve.complete
                    and curve.real_quote_reserves >= rung_reserve
                    and len(coin.buyers) >= GRAD_BUYERS
                    and coin.price >= 0.90 * coin.peak
                    and holding.cost_lamports < COIN_BUDGET):
                buy_flow, sell_flow = flow_sums(coin, slot)
                if buy_flow > sell_flow and buy(
                        mint, min(rung_size,
                                  COIN_BUDGET - holding.cost_lamports)):
                    coin.add_level += 1

    # --- fresh entries while position slots remain ---
    slots_free = caps["max_open_positions"] - state.committed_position_count()
    slots_free -= sum(1 for o in orders if o["side"] == "buy"
                      and o["mint"] not in state.positions)
    if slots_free > 0:
        ranked = []
        for mint in touched:
            coin = coins[mint]
            if mint in state.positions or mint in traded:
                continue
            scored = entry_score(state, mint, coin, slot)
            if scored is not None:
                score, slice_size = scored
                ranked.append((-score, mint, slice_size))
        for _, mint, slice_size in sorted(ranked)[:slots_free]:
            coin = coins[mint]
            if buy(mint, slice_size):
                coin.entered_slot = slot
                coin.peak_since_entry = coin.price
                coin.banked = False
                coin.quota = False
                coin.add_level = 0
                coin.lane = "grad"

    # --- guardrail quota probes, only if the 20-coin bar is at risk ---
    slots_free = caps["max_open_positions"] - state.committed_position_count()
    slots_free -= sum(1 for o in orders if o["side"] == "buy"
                      and o["mint"] not in state.positions)
    if (slots_free > 0 and len(traded) < QUOTA_MINTS
            and slot - first_slot >= QUOTA_AFTER_SLOTS):
        probes = []
        for mint, coin in coins.items():
            if mint in state.positions or mint in traded or coin.done:
                continue
            curve = state.curves.get(mint)
            if curve is None or curve.complete:
                continue
            if len(coin.buyers) >= 15 and curve.real_quote_reserves >= 10 * SOL:
                probes.append((-len(coin.buyers), mint))
        for _, mint in sorted(probes)[:slots_free]:
            coin = coins[mint]
            if buy(mint, QUOTA_SLICE):
                coin.entered_slot = slot
                coin.peak_since_entry = coin.price
                coin.quota = True

    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)
