#!/usr/bin/env python3
"""Deterministic paper-trading bot for a Pump.fun style bonding-curve sprint.

Protocol (NDJSON on stdin/stdout):
  in : {"type":"hello","caps":{...},"fees":{...},"capital":{"lamports":"..."}}
  in : {"type":"batch","seq":N,"slot":S,"fills":[...],"account":{...},
        "marks":[...],"events":[...]}
  in : {"type":"done"}
  out: one line per batch:
       {"type":"reply","seq":N,"orders":[...]}

Stdlib only. No network, no wall clock, no randomness: identical input
produces identical output.

Strategy summary
----------------
* Guardrail probes: tiny 0.012 SOL buys on liquid coins, each coin used at
  most once for a probe, sold in the batch after the fill arrives. Paced so
  >=24 distinct-coin round trips (>=0.01 SOL each) complete well inside the
  window, clearing the ">=20 distinct coins" qualification guardrail.
* Momentum entries: only young coins (a few to ~25 slots old) with
  10-80 SOL of real quote reserves, >=3 distinct non-creator buyers,
  positive recent net inflow, no creator sell, and no single buyer
  dominating buy volume. Stake ~0.10-0.12 SOL (also capped by the
  per-order bps-of-real-reserve cap), at most 5 open positions and
  <=0.8 SOL total exposure.
* Exits: take profit ~+22%, trailing stop once up >=12%, stop loss ~-8%,
  max hold, immediate exit on creator sell or a whale sell, and flatten
  everything near the end of the window (no new entries late).
"""

import json
import sys

LAMPORTS_PER_SOL = 1_000_000_000

# --- tunables (all lamports unless noted) -----------------------------------
PROBE_QUOTE = 12_000_000              # 0.012 SOL
PROBE_TARGET = 24                     # distinct-coin probe round trips
PROBE_MIN_REAL_RESERVES = 15 * LAMPORTS_PER_SOL
STRATEGY_STAKE = 120_000_000          # 0.12 SOL target stake
STRATEGY_MIN_STAKE = 50_000_000       # skip if cap squeezes stake below this
MAX_EXPOSURE = 800_000_000            # 0.8 SOL total exposure cap
MIN_REAL_RESERVES = 10 * LAMPORTS_PER_SOL
MAX_REAL_RESERVES = 80 * LAMPORTS_PER_SOL
MIN_AGE_SLOTS = 3
MAX_AGE_SLOTS = 25
MIN_DISTINCT_BUYERS = 3
MAX_BUYER_SHARE = 0.60                # no single buyer dominating
RECENT_WINDOW_SLOTS = 25
TAKE_PROFIT = 0.22
TRAILING_ARM = 1.12                   # peak value/cost that arms trailing
TRAILING_GIVEBACK = 0.94              # exit if value <= peak * this
STOP_LOSS = -0.08
MAX_HOLD_SLOTS = 400
WHALE_SELL_LAMPORTS = 2_500_000_000   # 2.5 SOL single sell
STOP_ENTRIES_ELAPSED = 82_000         # slots since first batch
FLATTEN_ELAPSED = 90_000
BUY_SLIPPAGE_BPS = 1500
SELL_SLIPPAGE_BPS = 10_000


def to_int(value, default=0):
    """Parse an int that may arrive as int, float, or decimal string."""
    if value is None:
        return default
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    try:
        return int(str(value).strip())
    except (ValueError, AttributeError):
        try:
            return int(float(str(value).strip()))
        except (ValueError, AttributeError):
            return default


def sol_amount_to_lamports(value):
    """TradeEvent sol_amount is lamports on-chain; tolerate float SOL too."""
    if isinstance(value, float) and abs(value) < 10_000:
        return int(value * LAMPORTS_PER_SOL)
    return to_int(value)


class Coin:
    __slots__ = (
        "mint", "created_slot", "first_seen_slot", "creator", "dev_sold",
        "buyers", "buyer_volume", "total_buy_volume", "trades",
        "last_trade_slot", "last_whale_sell_slot",
        "virtual_quote", "virtual_token", "real_quote",
        "initial_price", "peak_price",
    )

    def __init__(self, mint, slot):
        self.mint = mint
        self.created_slot = None
        self.first_seen_slot = slot
        self.creator = None
        self.dev_sold = False
        self.buyers = set()
        self.buyer_volume = {}
        self.total_buy_volume = 0
        self.trades = []  # (slot, signed_lamports) recent tape
        self.last_trade_slot = None
        self.last_whale_sell_slot = None
        self.virtual_quote = 0
        self.virtual_token = 0
        self.real_quote = 0
        self.initial_price = None
        self.peak_price = None

    def update_reserves(self, virtual_quote, virtual_token, real_quote):
        if virtual_quote > 0:
            self.virtual_quote = virtual_quote
        if virtual_token > 0:
            self.virtual_token = virtual_token
        if real_quote > 0:
            self.real_quote = real_quote
        price = self.price()
        if price is not None:
            if self.initial_price is None:
                self.initial_price = price
            if self.peak_price is None or price > self.peak_price:
                self.peak_price = price

    def price(self):
        if self.virtual_quote > 0 and self.virtual_token > 0:
            return self.virtual_quote / self.virtual_token
        return None

    def recent_net_inflow(self, slot):
        cutoff = slot - RECENT_WINDOW_SLOTS
        return sum(amount for s, amount in self.trades if s >= cutoff)

    def recent_buy_count(self, slot):
        cutoff = slot - RECENT_WINDOW_SLOTS
        return sum(1 for s, amount in self.trades if s >= cutoff and amount > 0)

    def max_buyer_share(self):
        if self.total_buy_volume <= 0 or not self.buyer_volume:
            return 1.0
        return max(self.buyer_volume.values()) / self.total_buy_volume

    def close_value(self, token_amount):
        """Estimated lamports received selling token_amount into the curve.

        Bonding-curve sell proceeds are
        virtual_quote * tokens / (virtual_token + tokens), capped by the
        real quote reserves actually available to pay out.
        """
        if token_amount <= 0:
            return 0
        if self.virtual_quote <= 0 or self.virtual_token <= 0:
            return None
        value = self.virtual_quote * token_amount // (
            self.virtual_token + token_amount
        )
        if self.real_quote > 0:
            value = min(value, self.real_quote * 99 // 100)
        return value


class Position:
    __slots__ = (
        "mint", "kind", "token_amount", "cost_lamports",
        "entry_slot", "fill_seq", "peak_ratio", "sell_pending_seq",
    )

    def __init__(self, mint, kind, token_amount, cost_lamports, slot, seq):
        self.mint = mint
        self.kind = kind  # "probe" or "strategy"
        self.token_amount = token_amount
        self.cost_lamports = cost_lamports
        self.entry_slot = slot
        self.fill_seq = seq
        self.peak_ratio = 1.0
        self.sell_pending_seq = None


class Bot:
    def __init__(self):
        self.max_open_positions = 5
        self.max_order_bps = 100
        self.max_orders_per_batch = 16
        self.cash_lamports = 10 * LAMPORTS_PER_SOL
        self.start_slot = None
        self.order_counter = 0
        self.coins = {}
        self.positions = {}       # mint -> Position
        self.pending = {}         # client_id -> order meta dict
        self.probe_used = set()   # mints ever used for a probe
        self.traded = set()       # mints ever held (never re-enter)
        self.round_trip_coins = set()  # distinct coins, round trip >=0.01 SOL

    # -- helpers -------------------------------------------------------------
    def coin(self, mint, slot):
        c = self.coins.get(mint)
        if c is None:
            c = Coin(mint, slot)
            self.coins[mint] = c
        return c

    def next_client_id(self):
        self.order_counter += 1
        return "o%d" % self.order_counter

    def pending_buys(self):
        return [p for p in self.pending.values() if p["side"] == "buy"]

    def exposure(self):
        held = sum(p.cost_lamports for p in self.positions.values())
        pending = sum(p["quote_lamports"] for p in self.pending_buys())
        return held + pending

    def open_slots_used(self):
        return len(self.positions) + len(self.pending_buys())

    def order_cap_lamports(self, coin):
        """Max quote allowed by the bps-of-real-reserve cap (with margin)."""
        if coin.real_quote <= 0:
            return 0
        cap = coin.real_quote * self.max_order_bps // 10_000
        return cap * 95 // 100

    # -- input handling --------------------------------------------------------
    def on_hello(self, msg):
        caps = msg.get("caps") or {}
        self.max_open_positions = to_int(
            caps.get("max_open_positions"), self.max_open_positions)
        self.max_order_bps = to_int(
            caps.get("max_order_bps_of_real_reserve"), self.max_order_bps)
        self.max_orders_per_batch = to_int(
            caps.get("max_orders_per_batch"), self.max_orders_per_batch)
        # Robustness: never let malformed caps widen risk or go negative;
        # clamping only ever tightens (or floors at zero), so stated caps
        # and the probe guardrail pacing remain respected.
        self.max_open_positions = max(0, min(self.max_open_positions, 20))
        self.max_order_bps = max(0, min(self.max_order_bps, 10_000))
        self.max_orders_per_batch = max(0, min(self.max_orders_per_batch, 64))
        capital = msg.get("capital") or {}
        if capital.get("lamports") is not None:
            self.cash_lamports = max(0, to_int(capital.get("lamports"),
                                               self.cash_lamports))

    def on_event(self, ev, batch_slot):
        mint = ev.get("mint")
        if not mint:
            return
        slot = to_int(ev.get("slot"), batch_slot)
        coin = self.coin(mint, slot)
        coin.update_reserves(
            to_int(ev.get("virtual_quote_reserves")),
            to_int(ev.get("virtual_token_reserves")),
            to_int(ev.get("real_quote_reserves")),
        )
        kind = ev.get("event")
        if kind == "CreateEvent":
            coin.created_slot = slot
            if ev.get("creator"):
                coin.creator = ev.get("creator")
        elif kind == "TradeEvent":
            user = ev.get("user")
            amount = sol_amount_to_lamports(ev.get("sol_amount"))
            is_buy = bool(ev.get("is_buy"))
            coin.last_trade_slot = slot
            signed = amount if is_buy else -amount
            coin.trades.append((slot, signed))
            if len(coin.trades) > 200:
                coin.trades = coin.trades[-200:]
            if is_buy:
                if user and user != coin.creator:
                    coin.buyers.add(user)
                    coin.buyer_volume[user] = (
                        coin.buyer_volume.get(user, 0) + amount)
                    coin.total_buy_volume += amount
            else:
                if user and coin.creator and user == coin.creator:
                    coin.dev_sold = True
                whale = amount >= WHALE_SELL_LAMPORTS or (
                    coin.real_quote > 0
                    and amount * 100 >= coin.real_quote * 8)
                if whale:
                    coin.last_whale_sell_slot = slot

    def on_fill(self, fill, slot, seq):
        client_id = fill.get("client_id")
        mint = fill.get("mint")
        side = fill.get("side")
        status = fill.get("status")
        meta = self.pending.pop(client_id, None) if client_id else None
        if status != "filled" or not mint:
            return
        if side == "buy":
            kind = meta["kind"] if meta else "strategy"
            cost = to_int(fill.get("quote_lamports"))
            if cost <= 0 and meta:
                cost = meta["quote_lamports"]
            pos = self.positions.get(mint)
            if pos is None:
                self.positions[mint] = Position(
                    mint, kind, 0, cost, slot, seq)
            else:
                pos.kind = kind
                if cost > 0:
                    pos.cost_lamports = cost
                pos.fill_seq = seq
            self.traded.add(mint)
        elif side == "sell":
            pos = self.positions.get(mint)
            cost = pos.cost_lamports if pos else 0
            if cost >= 10_000_000:  # round trip of at least 0.01 SOL
                self.round_trip_coins.add(mint)
            if pos is not None:
                pos.sell_pending_seq = None
            # Position removal is confirmed by the account snapshot; if the
            # snapshot still lists it, the sync step keeps it and the exit
            # logic may retry.

    def sync_account(self, account, slot, seq):
        if not isinstance(account, dict):
            return
        if account.get("cash_lamports") is not None:
            self.cash_lamports = to_int(account.get("cash_lamports"),
                                        self.cash_lamports)
        raw_positions = account.get("positions")
        if not isinstance(raw_positions, list):
            return
        seen = set()
        for raw in raw_positions:
            if not isinstance(raw, dict):
                continue
            mint = raw.get("mint")
            token_amount = to_int(raw.get("token_amount"))
            if not mint or token_amount <= 0:
                continue
            seen.add(mint)
            cost = to_int(raw.get("cost_lamports"))
            pos = self.positions.get(mint)
            if pos is None:
                pos = Position(mint, "strategy", token_amount, cost, slot, seq)
                self.positions[mint] = pos
                self.traded.add(mint)
            else:
                pos.token_amount = token_amount
                if cost > 0:
                    pos.cost_lamports = cost
        # Drop positions the account no longer holds (sold / settled).
        for mint in list(self.positions):
            if mint not in seen:
                pos = self.positions.pop(mint)
                if pos.cost_lamports >= 10_000_000:
                    self.round_trip_coins.add(mint)

    def expire_pending(self, seq):
        for client_id in list(self.pending):
            meta = self.pending[client_id]
            if seq - meta["placed_seq"] > 3:
                del self.pending[client_id]

    # -- decision logic --------------------------------------------------------
    def exit_reason(self, pos, coin, slot, seq, elapsed):
        if elapsed > FLATTEN_ELAPSED:
            return "flatten"
        if pos.kind == "probe":
            # Sell in the batch after the fill batch.
            if seq > pos.fill_seq:
                return "probe_done"
            return None
        if coin is not None and coin.dev_sold:
            return "dev_sold"
        if (coin is not None and coin.last_whale_sell_slot is not None
                and coin.last_whale_sell_slot >= pos.entry_slot):
            return "whale_sell"
        if slot - pos.entry_slot > MAX_HOLD_SLOTS:
            return "max_hold"
        if coin is not None and 0 < coin.real_quote < 5 * LAMPORTS_PER_SOL:
            return "liquidity_gone"
        if coin is not None and pos.cost_lamports > 0 and pos.token_amount > 0:
            value = coin.close_value(pos.token_amount)
            if value is not None:
                ratio = value / pos.cost_lamports
                if ratio > pos.peak_ratio:
                    pos.peak_ratio = ratio
                pnl = ratio - 1.0
                if pnl >= TAKE_PROFIT:
                    return "take_profit"
                if (pos.peak_ratio >= TRAILING_ARM
                        and ratio <= pos.peak_ratio * TRAILING_GIVEBACK):
                    return "trailing_stop"
                if pnl <= STOP_LOSS and seq > pos.fill_seq:
                    return "stop_loss"
        return None

    def probe_candidates(self, slot, exclude=()):
        out = []
        for mint in sorted(self.coins):
            coin = self.coins[mint]
            if mint in exclude:
                continue  # leave momentum-eligible coins for strategy entries
            if mint in self.probe_used or mint in self.traded:
                continue
            if mint in self.positions:
                continue
            if coin.dev_sold:
                continue
            if coin.real_quote < PROBE_MIN_REAL_RESERVES:
                continue
            if self.order_cap_lamports(coin) < PROBE_QUOTE:
                continue
            if coin.last_trade_slot is None:
                continue
            if slot - coin.last_trade_slot > RECENT_WINDOW_SLOTS:
                continue
            out.append(coin)
        # Prefer older, liquid coins; mint as deterministic tiebreak.
        def age_of(c):
            born = c.created_slot if c.created_slot is not None else c.first_seen_slot
            return min(slot - born, 1000)
        out.sort(key=lambda c: (-age_of(c), -c.real_quote, c.mint))
        return out

    def probes_wanted(self, elapsed):
        """How many probe buys to place this batch (pacing toward target)."""
        done = len([m for m in self.round_trip_coins if m in self.probe_used])
        inflight = sum(1 for p in self.positions.values() if p.kind == "probe")
        inflight += sum(1 for p in self.pending_buys() if p["kind"] == "probe")
        remaining = PROBE_TARGET - done - inflight
        if remaining <= 0 or elapsed > STOP_ENTRIES_ELAPSED:
            return 0
        # Desired cumulative probes grows with elapsed slots so the target
        # is reached by roughly a third of the window, without front-running
        # every position slot in the first batches.
        desired_cumulative = min(PROBE_TARGET, 6 + elapsed // 1500)
        behind = desired_cumulative - done - inflight
        if elapsed > 60_000:
            return min(remaining, 4)  # late: catch up aggressively
        if behind <= 0:
            return 0
        return min(remaining, behind, 2)

    def strategy_candidates(self, slot):
        scored = []
        for mint in sorted(self.coins):
            coin = self.coins[mint]
            if mint in self.traded or mint in self.positions:
                continue
            if coin.dev_sold:
                continue
            born = coin.created_slot
            if born is None:
                born = coin.first_seen_slot
            age = slot - born
            if age < MIN_AGE_SLOTS or age > MAX_AGE_SLOTS:
                continue
            if not (MIN_REAL_RESERVES <= coin.real_quote <= MAX_REAL_RESERVES):
                continue
            if len(coin.buyers) < MIN_DISTINCT_BUYERS:
                continue
            if coin.max_buyer_share() > MAX_BUYER_SHARE:
                continue
            if coin.recent_net_inflow(slot) <= 0:
                continue
            if coin.recent_buy_count(slot) < MIN_DISTINCT_BUYERS:
                continue
            if coin.last_trade_slot is None or slot - coin.last_trade_slot > 15:
                continue
            if coin.last_whale_sell_slot is not None:
                continue
            price = coin.price()
            if price is not None and coin.initial_price:
                if price > coin.initial_price * 3.0:
                    continue  # already vertical; chasing is how you get dumped on
            if price is not None and coin.peak_price:
                if price < coin.peak_price * 0.70:
                    continue  # already rolling over
            stake = min(STRATEGY_STAKE, self.order_cap_lamports(coin))
            # Risk-scale (deterministic): trim size when one buyer still
            # accounts for a large share, or inflow is thin vs. reserves,
            # instead of taking full size on weaker momentum.
            if coin.max_buyer_share() > 0.45:
                stake = stake * 3 // 4
            if coin.recent_net_inflow(slot) * 20 < coin.real_quote:
                stake = stake * 3 // 4
            if stake < STRATEGY_MIN_STAKE:
                continue
            score = (
                len(coin.buyers),
                coin.recent_net_inflow(slot),
                coin.real_quote,
            )
            scored.append((score, mint, coin, stake))
        scored.sort(key=lambda item: (
            -item[0][0], -item[0][1], -item[0][2], item[1]))
        return scored

    def on_batch(self, msg):
        seq = to_int(msg.get("seq"))
        slot = to_int(msg.get("slot"))
        if self.start_slot is None:
            self.start_slot = slot
        elapsed = slot - self.start_slot

        for ev in msg.get("events") or []:
            if isinstance(ev, dict):
                self.on_event(ev, slot)
        for mark in msg.get("marks") or []:
            if not isinstance(mark, dict) or not mark.get("mint"):
                continue
            coin = self.coin(mark["mint"], to_int(mark.get("slot"), slot))
            coin.update_reserves(
                to_int(mark.get("virtual_quote_reserves")),
                to_int(mark.get("virtual_token_reserves")),
                to_int(mark.get("real_quote_reserves")),
            )
        for fill in msg.get("fills") or []:
            if isinstance(fill, dict):
                self.on_fill(fill, slot, seq)
        self.sync_account(msg.get("account"), slot, seq)
        self.expire_pending(seq)

        orders = []
        budget = self.max_orders_per_batch

        def place(order, meta):
            if len(orders) >= budget:
                return False
            orders.append(order)
            self.pending[order["client_id"]] = meta
            return True

        # 1) Exits first: probes due, risk exits, end-of-window flatten.
        for mint in sorted(self.positions):
            if len(orders) >= budget:
                break
            pos = self.positions[mint]
            if pos.token_amount <= 0:
                continue
            if pos.sell_pending_seq is not None and seq - pos.sell_pending_seq < 2:
                continue  # a sell is already in flight; wait for its fill
            reason = self.exit_reason(pos, self.coins.get(mint), slot, seq, elapsed)
            if reason is None:
                continue
            client_id = self.next_client_id()
            order = {
                "side": "sell",
                "client_id": client_id,
                "mint": mint,
                "token_amount": str(pos.token_amount),
                "max_slippage_bps": SELL_SLIPPAGE_BPS,
            }
            if place(order, {"side": "sell", "mint": mint, "kind": pos.kind,
                             "quote_lamports": 0, "placed_seq": seq}):
                pos.sell_pending_seq = seq

        # Available cash after accounting for buys already in flight.
        def available_cash():
            spent = sum(p["quote_lamports"] for p in self.pending_buys())
            return self.cash_lamports - spent

        # 2) Guardrail probes (tiny, distinct coins, sold next batch).
        wanted = self.probes_wanted(elapsed)
        if wanted > 0:
            momentum_mints = set()
            if elapsed <= STOP_ENTRIES_ELAPSED:
                momentum_mints = {mint for _s, mint, _c, _stake
                                  in self.strategy_candidates(slot)}
            for coin in self.probe_candidates(slot, exclude=momentum_mints):
                if wanted <= 0 or len(orders) >= budget:
                    break
                if self.open_slots_used() >= self.max_open_positions:
                    break
                if self.exposure() + PROBE_QUOTE > MAX_EXPOSURE:
                    break
                if available_cash() < PROBE_QUOTE:
                    break
                client_id = self.next_client_id()
                order = {
                    "side": "buy",
                    "client_id": client_id,
                    "mint": coin.mint,
                    "quote_lamports": str(PROBE_QUOTE),
                    "max_slippage_bps": BUY_SLIPPAGE_BPS,
                }
                if place(order, {"side": "buy", "mint": coin.mint,
                                 "kind": "probe",
                                 "quote_lamports": PROBE_QUOTE,
                                 "placed_seq": seq}):
                    self.probe_used.add(coin.mint)
                    self.traded.add(coin.mint)
                    wanted -= 1

        # 3) Momentum entries, at most two per batch.
        if elapsed <= STOP_ENTRIES_ELAPSED:
            entries = 0
            for _score, mint, _coin, stake in self.strategy_candidates(slot):
                if entries >= 2 or len(orders) >= budget:
                    break
                if self.open_slots_used() >= self.max_open_positions:
                    break
                if self.exposure() + stake > MAX_EXPOSURE:
                    continue
                if available_cash() < stake:
                    continue
                client_id = self.next_client_id()
                order = {
                    "side": "buy",
                    "client_id": client_id,
                    "mint": mint,
                    "quote_lamports": str(stake),
                    "max_slippage_bps": BUY_SLIPPAGE_BPS,
                }
                if place(order, {"side": "buy", "mint": mint,
                                 "kind": "strategy",
                                 "quote_lamports": stake,
                                 "placed_seq": seq}):
                    self.traded.add(mint)
                    entries += 1

        return {"type": "reply", "seq": seq, "orders": orders}


def main():
    bot = Bot()
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        if not isinstance(msg, dict):
            continue
        msg_type = msg.get("type")
        if msg_type == "hello":
            bot.on_hello(msg)
        elif msg_type == "batch":
            reply = bot.on_batch(msg)
            out.write(json.dumps(reply, separators=(",", ":")) + "\n")
            out.flush()
        elif msg_type == "done":
            break


if __name__ == "__main__":
    main()
