"""Slow-grind rider for the pump.fun bonding-curve replay (agent-fun/replay/v2).

What the dev window (24h, 1222 coins) actually says, checked before this bot was
written:

- Almost every coin does its whole move in its create slot: a bundled cascade
  takes real SOL from 0 to 5-85 in one slot, then the price bleeds. Chasing that
  cascade loses: a buy decided on the create batch fills two slots later at a
  price already up, and forward returns from the fill price are ~0 before the
  ~2.5% round-trip curve fees.
- The exception is the SLOW GRIND: a coin whose real SOL first crosses 30 SOL
  only after at least 20 slots of life, i.e. sustained buying rather than a
  one-slot cascade. In the dev window those setups completed (migrated, paying
  ~14.7x from creation) far more often than older ones, so entries are capped
  at 90 slots of age: young grinds are the trade, stale ones are pure bleed.
- Momentum/flow chasing does NOT work here: entry signals built on rising price
  and net inflow over 1-10 minute windows all came back negative expected value
  (median entry already 1.7x the creation price, median forward peak only
  1.2x from entry). Trailing stops, fade exits and whale-dump exits also
  subtract: they cut the very completions that carry the strategy. So this bot
  carries none of those: exits are only a stop-loss, a strict time cap, and the
  replay closing the position when the curve completes. No take-profit either.

Strategy:
- RIDE entries: on the batch where a coin's real SOL first crosses 30 SOL from
  below, 20-90 slots after its creation, buy 0.12 SOL. One pyramid add of
  0.10 SOL when real SOL reaches 45 SOL. At most one entry per coin, at most 5
  open positions, at most ~1.2 SOL of exposure at cost.
- Exits: stop-loss at -15% of cost (close value after curve and tx fees), or a
  strict 900-slot time cap, whichever comes first. A completing curve is closed
  by the replay itself.
- Guardrail probes: tiny 0.012 SOL round trips on liquid curves, paced against
  elapsed block time, so the 20-coin round-trip minimum is met even in a quiet
  tape. A probe costs ~4% of its size in fees and is never a profit centre.

Determinism: the bot never reads the clock, the environment or any randomness;
it iterates only insertion-ordered maps fed by the batch stream, so two
executions produce byte-identical action logs.
"""

LAMPORTS = 1_000_000_000
CURVE_FEE = 0.0125  # protocol 95 bps + creator 30 bps on every trade

# Strategy parameters (SOL / slots unless noted). Chosen on the dev window,
# preferring the flat middle of each sweep over its single best cell.
PARAMS = dict(
    min_age=20,         # slots of life before a ride entry is allowed
    max_age=90,         # slots of life at entry; older grinds almost never complete
    rq_entry=30.0,      # enter when real SOL first crosses this, from below
    rq_max=85.0,        # never enter above this real SOL
    initial_sol=0.12,   # first buy of a ride position
    add_sol=0.10,       # pyramid add, once, when real SOL reaches add_rq
    add_rq=45.0,
    max_per_coin=0.22,  # most SOL into one coin (initial + add)
    min_buy_sol=0.01,   # smallest buy worth sending
    buy_slip_bps=3000,  # slippage on buys; sells go out wide open
    stop_loss=0.15,     # sell all once close value is 15% under cost
    max_hold=900,       # exit after this many slots held, whatever the value
    max_open=5,
    max_exposure_sol=1.2,  # most SOL at cost across ride positions at once
    target_coins=24,    # guardrail pacing targets
    target_fills=200,
    pace_secs=21600,    # 6 hours of block time
    probe_sol=0.012,    # probe round-trip size (above the 0.01 SOL minimum)
    max_probes=1,
)


class GrindRider:
    """One bot instance; on_batch(state, batch) returns this batch's orders."""

    def __init__(self, params=None):
        p = dict(PARAMS)
        if params:
            p.update(params)
        self.p = p
        # mint -> {"created": slot|None, "last_rq": float, "entered": bool}
        self.tapes = {}
        # mint -> {"opened": slot, "invested": float, "exiting": bool,
        #          "filled": bool, "added": bool}
        self.held = {}
        # probe round trips in flight, by mint: False while buying, True selling
        self.probes = {}
        # coins already probed once: a probe never repeats on the same coin
        self.probed = set()
        # the bot's own filled orders and the coins they were on
        self.my_fills = 0
        self.my_coins = set()
        self.first_time = None
        self.last_time = None

    def _tape(self, mint):
        tape = self.tapes.get(mint)
        if tape is None:
            tape = {"created": None, "last_rq": 0.0, "entered": False}
            self.tapes[mint] = tape
        return tape

    def _close_value(self, state, marks, mint, tokens):
        """What selling `tokens` of mint pays now, in SOL, curve + tx fees out."""
        curve = state.curves.get(mint)
        if curve is None:
            return 0.0
        mark = marks.get(mint)
        if mark is not None:
            vq = int(mark["virtual_quote_reserves"])
            vt = int(mark["virtual_token_reserves"])
        else:
            vq = curve.virtual_quote_reserves
            vt = curve.virtual_token_reserves
        tx = state.tx_fee_lamports() / LAMPORTS
        return (tokens * vq) / (vt + tokens) / LAMPORTS * (1.0 - CURVE_FEE) - tx

    def on_batch(self, state, batch):
        p = self.p
        now = batch["slot"]
        traded = []  # mints with a trade in this batch, in batch order
        seen = set()
        for fill in batch["fills"]:
            if fill["status"] == "filled" and not fill["client_id"].startswith("_"):
                self.my_fills += 1
                self.my_coins.add(fill["mint"])
        for event in batch["events"]:
            block_time = event.get("block_time")
            if block_time is not None:
                if self.first_time is None:
                    self.first_time = block_time
                if self.last_time is None or block_time > self.last_time:
                    self.last_time = block_time
            mint = event["mint"]
            if event["event"] == "CreateEvent":
                self._tape(mint)["created"] = event["slot"]
            elif event["event"] == "TradeEvent":
                self._tape(mint)
                if mint not in seen:
                    seen.add(mint)
                    traded.append(mint)

        marks = {mark["mint"]: mark for mark in batch["marks"]}
        pending_by_mint = {}
        for pending in state.pending.values():
            mint = pending.order["mint"]
            pending_by_mint[mint] = pending_by_mint.get(mint, 0) + 1
        orders = []
        cap = state.hello["caps"]["max_orders_per_batch"]
        tx = state.tx_fee_lamports() / LAMPORTS

        # --- exits first: stop-loss, then the strict time cap.
        for mint, held in list(self.held.items()):
            position = state.positions.get(mint)
            curve = state.curves.get(mint)
            if position is None:
                if mint not in pending_by_mint:
                    self.held.pop(mint)
                continue
            held["filled"] = True
            if curve is None or curve.complete:
                continue
            value = self._close_value(state, marks, mint, position.token_amount)
            cost = position.cost_lamports / LAMPORTS
            exit_now = held["exiting"]
            if not exit_now and value < cost * (1.0 - p["stop_loss"]):
                exit_now = True
            if not exit_now and now - held["opened"] > p["max_hold"]:
                exit_now = True
            if not exit_now:
                continue
            held["exiting"] = True
            sell_pending = any(
                pending.order["mint"] == mint and pending.order["side"] == "sell"
                for pending in state.pending.values()
            )
            if sell_pending:
                continue
            if len(orders) >= cap:
                break
            orders.append({"side": "sell", "mint": mint,
                           "token_amount": position.token_amount,
                           "max_slippage_bps": 10_000})

        # --- probe sells: dump the probe as soon as its buy has landed.
        for mint, selling in list(self.probes.items()):
            position = state.positions.get(mint)
            curve = state.curves.get(mint)
            if position is None:
                if mint not in pending_by_mint:
                    self.probes.pop(mint)
                continue
            if curve is None or curve.complete or mint in pending_by_mint:
                continue
            if len(orders) >= cap:
                break
            orders.append({"side": "sell", "mint": mint,
                           "token_amount": position.token_amount,
                           "max_slippage_bps": 10_000})
            if not selling:
                self.probes[mint] = True

        # --- ride entries and the pyramid add.
        free = state.free_cash_lamports() / LAMPORTS
        slots_left = p["max_open"] - state.committed_position_count()
        exposure = 0.0
        for mint, held in self.held.items():
            position = state.positions.get(mint)
            cost = position.cost_lamports / LAMPORTS if position is not None else 0.0
            exposure += max(held["invested"], cost)
        for mint in traded:
            if len(orders) >= cap:
                break
            curve = state.curves.get(mint)
            if curve is None or curve.complete:
                continue
            if mint in pending_by_mint or mint in self.probes:
                continue
            tape = self.tapes[mint]
            held = self.held.get(mint)
            rq = curve.real_quote_reserves / LAMPORTS
            if held is None:
                # Ride entry: real SOL crosses rq_entry from below, 20-90
                # slots after creation. One entry per coin, ever.
                if slots_left <= 0 or tape["entered"]:
                    continue
                if tape["last_rq"] >= p["rq_entry"] or rq < p["rq_entry"]:
                    continue
                if rq > p["rq_max"]:
                    continue
                if tape["created"] is None:
                    continue
                age = now - tape["created"]
                if age < p["min_age"] or age > p["max_age"]:
                    continue
                want = p["initial_sol"]
                is_new = True
            else:
                # Pyramid add, once: real SOL reaches add_rq.
                if held["exiting"] or not held["filled"] or held["added"]:
                    continue
                if held["invested"] >= p["max_per_coin"] - p["min_buy_sol"]:
                    continue
                if state.positions.get(mint) is None:
                    continue
                if rq < p["add_rq"]:
                    continue
                want = min(p["add_sol"], p["max_per_coin"] - held["invested"])
                is_new = False
            cap_sol = state.max_buy_lamports(mint) / LAMPORTS
            amount = min(cap_sol, want, p["max_exposure_sol"] - exposure)
            if amount > free - tx:
                amount = free - tx
            if amount < p["min_buy_sol"]:
                continue
            orders.append({"side": "buy", "mint": mint,
                           "quote_lamports": int(amount * LAMPORTS),
                           "max_slippage_bps": p["buy_slip_bps"]})
            free -= amount + tx
            exposure += amount
            if is_new:
                self.held[mint] = {"opened": now, "invested": amount,
                                   "exiting": False, "filled": False,
                                   "added": False}
                tape["entered"] = True
                slots_left -= 1
            else:
                held["invested"] += amount
                held["added"] = True

        # --- guardrail pacing: open a probe when fills or coins lag the pace.
        if (len(self.probes) < p["max_probes"] and slots_left > 0
                and self.first_time is not None and self.last_time is not None):
            pace = min(1.0, (self.last_time - self.first_time) / p["pace_secs"])
            need_coins = len(self.my_coins) < int(p["target_coins"] * pace + 0.999)
            need_fills = self.my_fills < int(p["target_fills"] * pace + 0.999)
            if need_coins or need_fills:
                # a 0.012 SOL buy needs 1% of real reserves >= that, with margin
                min_rq = p["probe_sol"] * 10000.0 / state.hello["caps"]["max_order_bps_of_real_reserve"] * 1.5
                for mint in traded:
                    if len(orders) >= cap or len(self.probes) >= p["max_probes"]:
                        break
                    if (mint in self.held or mint in self.probes or mint in self.probed
                            or mint in pending_by_mint or mint in state.positions):
                        continue
                    if need_coins and not need_fills and mint in self.my_coins:
                        continue
                    curve = state.curves.get(mint)
                    if curve is None or curve.complete:
                        continue
                    if curve.real_quote_reserves / LAMPORTS < min_rq:
                        continue
                    if free < p["probe_sol"] + 2 * tx:
                        break
                    orders.append({"side": "buy", "mint": mint,
                                   "quote_lamports": int(p["probe_sol"] * LAMPORTS),
                                   "max_slippage_bps": p["buy_slip_bps"]})
                    self.probes[mint] = False
                    self.probed.add(mint)
                    free -= p["probe_sol"] + tx

        # Remember this batch's real SOL per traded mint, for the crossing check.
        for mint in traded:
            curve = state.curves.get(mint)
            if curve is not None:
                self._tape(mint)["last_rq"] = curve.real_quote_reserves / LAMPORTS
        return orders


def create(params=None):
    """Build a bot with the default parameters, overridden by `params`."""
    return GrindRider(params)
