"""Deterministic Pump.fun 6H paper-trading bot (agent-fun/replay/v2).

Paper money only: 10 SOL of simulated capital, ranked by net PnL after
fees, no wallet, no signing, no network, no randomness, no clock reads.
The same tape always produces the same orders.

Idea in one paragraph: most fresh pump.fun curves die, and the round-trip
fees (about 1.25% each way plus a fixed tx fee) punish churn, so this bot
trades rarely and only with confirmation. A main entry needs a liquid
curve whose price climbed moderately over the lookback window on dominant
net buy inflow from a growing crowd of distinct buyers, still holding
near its recent peak. Exits are a hard stop, a take-profit, a trailing
stop once in profit, a sell-flow fade, a stale-tape exit and a time stop.
Separately, tiny paced probes on fresh liquid coins build the guardrail's
20 distinct round trips at minimal expected cost; main trades count
toward that total too, so probes stop once it is safely covered.
"""

import os
import sys
from collections import deque

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

LAMPORTS = makefun_bot.LAMPORTS_PER_SOL
MIN_ROUND_TRIP = 10_000_000          # 0.01 SOL guardrail floor per coin
ROUND_TRIP_GOAL = 24                 # guardrail is 20; keep a buffer

# --- main-entry signal -------------------------------------------------
LOOKBACK_SLOTS = 220                 # ~90 seconds of tape
MIN_SIGNAL_SPAN = 60                 # need at least this much history
RISE_MIN = 0.06                      # climbed at least 6% ...
RISE_MAX = 0.45                      # ... but not already vertical
REAL_SOL_FLOOR = 8.0                 # real SOL in the curve
NET_INFLOW_FLOOR = 1.0               # net buy SOL over the window
FLOW_DOMINANCE = 2.2                 # buy SOL >= 2.2x sell SOL
MIN_BUYERS = 8                       # distinct buyers seen on the coin
NEAR_PEAK = 0.92                     # price >= 92% of window peak
MAX_AGE_SLOTS = 6_000                # ignore stale curves for entry

# --- sizing / risk ------------------------------------------------------
TICKET_LAMPORTS = LAMPORTS // 4      # 0.25 SOL per main entry
CASH_RESERVE = LAMPORTS              # never spend the last 1 SOL
ENTRY_COOLDOWN = 40                  # slots between main entries
MAX_MAIN_ENTRIES = 60                # hard churn cap for 6 hours
REENTRY_BLOCK = 800                  # slots before re-entering a coin
MAX_ENTRIES_PER_MINT = 2
STOP_LOSS = 0.92                     # value/cost at or below -> sell
TAKE_PROFIT = 1.28
TRAIL_ARM = 1.12                     # trailing stop arms at +12%
TRAIL_WIDTH = 0.94                   # sell 6% below the peak ratio
MAX_HOLD_SLOTS = 3_000               # time stop (~20 minutes)
STALE_SLOTS = 600                    # no trades -> tape is dead, exit

# --- guardrail probes ---------------------------------------------------
PROBE_LAMPORTS = 13_000_000          # 0.013 SOL, just over the floor
PROBE_EVERY = 55                     # slots between probes
PROBE_HOLD = 110                     # slots before a probe is sold
PROBE_REAL_FLOOR = 2.5               # real SOL so the size cap allows it
PROBE_MAX_AGE = 1_500
PROBE_MIN_TRADES = 5

ENTRY_SLIPPAGE_BPS = 300
EXIT_SLIPPAGE_BPS = 800
PROBE_SLIPPAGE_BPS = 700


class Coin:
    """Per-mint tape memory: samples, flow totals, crowd, trade state."""

    __slots__ = (
        "born_slot", "creator", "samples", "buy_sol", "sell_sol",
        "buyers", "last_trade_slot", "entries", "blocked_until",
        "probed", "first_price",
    )

    def __init__(self, slot, creator):
        self.born_slot = slot
        self.creator = creator
        # (slot, price, cum_buy_sol, cum_sell_sol, buyer_count)
        self.samples = deque(maxlen=400)
        self.buy_sol = 0.0
        self.sell_sol = 0.0
        self.buyers = set()
        self.last_trade_slot = slot
        self.entries = 0
        self.blocked_until = -1
        self.probed = False
        self.first_price = None


class PositionMeta:
    __slots__ = ("kind", "entry_slot", "peak_ratio")

    def __init__(self, kind, slot):
        self.kind = kind            # "main" or "probe"
        self.entry_slot = slot
        self.peak_ratio = 1.0


coins = {}
meta = {}                           # mint -> PositionMeta for open/pending
bought_mints = set()                # filled buys >= round-trip floor
round_trips = set()                 # mints with a completed round trip
last_main_slot = -10**9
last_probe_slot = -10**9
main_entries = 0
first_slot = None                   # slot of the first batch seen


def price_of(curve):
    if curve.virtual_token_reserves <= 0:
        return None
    return curve.virtual_quote_reserves / curve.virtual_token_reserves


def value_ratio(state, mint):
    """Mark value of the holding over its recorded cost, or None."""
    holding = state.positions.get(mint)
    curve = state.curves.get(mint)
    if holding is None or curve is None or holding.cost_lamports <= 0:
        return None
    price = price_of(curve)
    if price is None:
        return None
    return holding.token_amount * price / holding.cost_lamports


def ingest(state, batch):
    """Fold this batch's events and fills into the tape memory."""
    slot = batch["slot"]
    traded = []
    for e in batch["events"]:
        mint = e["mint"]
        kind = e["event"]
        if kind == "CreateEvent":
            if mint not in coins:
                coins[mint] = Coin(slot, e.get("creator"))
            continue
        coin = coins.get(mint)
        if coin is None:
            coin = coins[mint] = Coin(slot, e.get("creator"))
        if kind != "TradeEvent":
            continue
        amount = int(e.get("quote_amount") or e.get("sol_amount") or 0) / LAMPORTS
        if e.get("is_buy"):
            coin.buy_sol += amount
            if e.get("user"):
                coin.buyers.add(e["user"])
        else:
            coin.sell_sol += amount
        coin.last_trade_slot = slot
        if mint not in traded:
            traded.append(mint)
    for mint in traded:
        coin = coins[mint]
        curve = state.curves.get(mint)
        if curve is None:
            continue
        price = price_of(curve)
        if price is None or price <= 0:
            continue
        if coin.first_price is None:
            coin.first_price = price
        coin.samples.append(
            (slot, price, coin.buy_sol, coin.sell_sol, len(coin.buyers))
        )
    for f in batch["fills"]:
        if f.get("status") != "filled":
            continue
        mint = f["mint"]
        if f["side"] == "buy" and int(f.get("quote_lamports") or 0) >= MIN_ROUND_TRIP:
            bought_mints.add(mint)
        elif f["side"] == "sell" and mint in bought_mints:
            round_trips.add(mint)


def window(coin, slot):
    """Oldest sample inside the lookback plus the window peak price."""
    base = None
    peak = 0.0
    for sample in coin.samples:
        if sample[0] >= slot - LOOKBACK_SLOTS:
            if base is None:
                base = sample
            peak = max(peak, sample[1])
    return base, peak


def signal_ok(state, mint, slot):
    coin = coins[mint]
    curve = state.curves.get(mint)
    if curve is None or curve.complete:
        return False
    if slot - coin.born_slot > MAX_AGE_SLOTS or coin.entries >= MAX_ENTRIES_PER_MINT:
        return False
    if slot < coin.blocked_until or len(coin.buyers) < MIN_BUYERS:
        return False
    if curve.real_quote_reserves / LAMPORTS < REAL_SOL_FLOOR:
        return False
    price = price_of(curve)
    if price is None or price <= 0 or not coin.samples:
        return False
    base, peak = window(coin, slot)
    if base is None or slot - base[0] < MIN_SIGNAL_SPAN or base[1] <= 0:
        return False
    rise = price / base[1] - 1.0
    if not RISE_MIN <= rise <= RISE_MAX:
        return False
    if peak <= 0 or price < NEAR_PEAK * peak:
        return False
    bought = coin.buy_sol - base[2]
    sold = coin.sell_sol - base[3]
    if bought - sold < NET_INFLOW_FLOOR:
        return False
    if bought < FLOW_DOMINANCE * max(sold, 0.05):
        return False
    return len(coin.buyers) > base[4]      # crowd still growing


def exit_reason(state, mint, slot):
    """Why this open position should be sold now, or None to hold."""
    m = meta.get(mint)
    coin = coins.get(mint)
    curve = state.curves.get(mint)
    if curve is not None and curve.complete:
        return None                        # harness closes it for us
    ratio = value_ratio(state, mint)
    held = slot - m.entry_slot if m else 0
    if m is not None and m.kind == "probe":
        if held >= PROBE_HOLD:
            return "probe done"
        if ratio is not None and (ratio <= 0.90 or ratio >= 1.20):
            return "probe band"
        return None
    if ratio is not None:
        if m is not None:
            m.peak_ratio = max(m.peak_ratio, ratio)
        if ratio <= STOP_LOSS:
            return "stop loss"
        if ratio >= TAKE_PROFIT:
            return "take profit"
        if m is not None and m.peak_ratio >= TRAIL_ARM and ratio <= m.peak_ratio * TRAIL_WIDTH:
            return "trailing stop"
    if held >= MAX_HOLD_SLOTS:
        return "time stop"
    if coin is not None and slot - coin.last_trade_slot >= STALE_SLOTS:
        return "stale tape"
    if coin is not None and coin.samples:
        base, _ = window(coin, slot)
        if base is not None and slot - base[0] >= MIN_SIGNAL_SPAN:
            bought = coin.buy_sol - base[2]
            sold = coin.sell_sol - base[3]
            if sold > bought + 0.5 and ratio is not None and ratio < 1.05:
                return "sell-flow fade"
    return None


def on_batch(state, batch):
    global last_main_slot, last_probe_slot, main_entries, first_slot
    slot = batch["slot"]
    if first_slot is None:
        first_slot = slot
    ingest(state, batch)
    caps = state.hello["caps"]
    tx = state.tx_fee_lamports()
    free = state.free_cash_lamports()
    orders = []

    def room():
        return len(orders) < caps["max_orders_per_batch"]

    # 1) Exits first: they free position slots and lock in the result.
    pending_mints = {p.order["mint"] for p in state.pending.values()}
    for mint in sorted(state.positions):
        if not room() or mint in pending_mints:
            continue
        if exit_reason(state, mint, slot) is None:
            continue
        orders.append({
            "side": "sell", "mint": mint,
            "token_amount": state.positions[mint].token_amount,
            "max_slippage_bps": EXIT_SLIPPAGE_BPS,
        })
        coin = coins.get(mint)
        if coin is not None:
            coin.blocked_until = slot + REENTRY_BLOCK
        meta.pop(mint, None)
        free -= tx

    committed = state.committed_position_count() + sum(
        1 for o in orders if o["side"] == "buy"
    )
    # Sells sent this batch still occupy their slot until they fill, so
    # committed_position_count() (held + pending buys) is the safe count.

    # 2) One main entry at most per cooldown window, best tape first.
    if (
        room()
        and committed < caps["max_open_positions"]
        and slot - last_main_slot >= ENTRY_COOLDOWN
        and main_entries < MAX_MAIN_ENTRIES
        and free - CASH_RESERVE >= MIN_ROUND_TRIP + tx
    ):
        candidates = []
        for mint in sorted(coins):
            held_meta = meta.get(mint)
            if mint in pending_mints:
                continue
            # A probe on a coin that later confirms momentum upgrades to
            # a main position instead of blocking the entry.
            if held_meta is not None and held_meta.kind != "probe":
                continue
            if mint in state.positions and held_meta is None:
                continue
            if signal_ok(state, mint, slot):
                coin = coins[mint]
                base, _ = window(coin, slot)
                net = (coin.buy_sol - base[2]) - (coin.sell_sol - base[3])
                candidates.append((-net, mint))
        candidates.sort()
        for _, mint in candidates:
            cap = state.max_buy_lamports(mint)
            amount = min(TICKET_LAMPORTS, cap, free - CASH_RESERVE - tx)
            if amount < MIN_ROUND_TRIP:
                continue
            orders.append({
                "side": "buy", "mint": mint, "quote_lamports": amount,
                "max_slippage_bps": ENTRY_SLIPPAGE_BPS,
            })
            coins[mint].entries += 1
            meta[mint] = PositionMeta("main", slot)
            last_main_slot = slot
            main_entries += 1
            free -= amount + tx
            committed += 1
            break

    # 3) Paced guardrail probe while round trips are short of the goal.
    # Late in the window with the bar still unmet, probes matter more
    # than reserving slots: pace faster and allow one more position.
    elapsed = slot - first_slot
    probe_urgent = elapsed > 20_000 and len(round_trips) < 20
    probe_every = 25 if probe_urgent else PROBE_EVERY
    probe_committed_cap = caps["max_open_positions"] - (1 if probe_urgent else 2)
    if (
        room()
        and len(round_trips) < ROUND_TRIP_GOAL
        and committed <= probe_committed_cap
        and slot - last_probe_slot >= probe_every
        and free - CASH_RESERVE >= PROBE_LAMPORTS + tx
    ):
        for mint in sorted(coins):
            coin = coins[mint]
            curve = state.curves.get(mint)
            if (
                coin.probed or mint in bought_mints or mint in state.positions
                or mint in pending_mints or mint in meta
                or curve is None or curve.complete
                or slot - coin.born_slot > PROBE_MAX_AGE
                or curve.trades < PROBE_MIN_TRADES
                or curve.real_quote_reserves / LAMPORTS < PROBE_REAL_FLOOR
                or state.max_buy_lamports(mint) < PROBE_LAMPORTS
            ):
                continue
            price = price_of(curve)
            if price is None or coin.first_price is None:
                continue
            if price < 0.5 * coin.first_price:   # already collapsing
                continue
            if price > 1.15 * coin.first_price:
                continue   # already running: save it for a main entry
            orders.append({
                "side": "buy", "mint": mint,
                "quote_lamports": PROBE_LAMPORTS,
                "max_slippage_bps": PROBE_SLIPPAGE_BPS,
            })
            coin.probed = True
            meta[mint] = PositionMeta("probe", slot)
            last_probe_slot = slot
            free -= PROBE_LAMPORTS + tx
            committed += 1
            break

    # Drop meta for positions that vanished (harness close / write-off).
    for mint in list(meta):
        if mint not in state.positions and mint not in pending_mints:
            if slot - meta[mint].entry_slot > 10:
                meta.pop(mint, None)
    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)
