"""GrindRider: a slow-grind pump.fun paper-trading strategy.

The bot rides only coins whose real SOL first crosses 30 SOL between 20
and 90 slots after creation. It buys 0.12 SOL, adds 0.10 SOL once when
real SOL reaches 45 SOL and the price sits above the entry price, and
exits on exactly two triggers: a -15% stop-loss on close value, or a
strict 900-slot time cap. There is no take-profit and no trailing stop,
so a curve that completes can pay the full ride.

Tiny 0.012 SOL probe round trips, paced against elapsed block time over
the six-hour window, keep the round-trip guardrail met. Every decision
is a pure function of the replay batches: no clock, no randomness, and
insertion-ordered maps only, so two runs produce identical action logs.
"""

LAMPORTS_PER_SOL = 1_000_000_000

RIDE_CROSS_SOL = 30
RIDE_MIN_AGE_SLOTS = 20
RIDE_MAX_AGE_SLOTS = 90
RIDE_BUY_LAMPORTS = 120_000_000
ADD_AT_SOL = 45
ADD_BUY_LAMPORTS = 100_000_000
MAX_EXPOSURE_LAMPORTS = 1_200_000_000
STOP_LOSS_NUM = 85
STOP_LOSS_DEN = 100
TIME_CAP_SLOTS = 900
PROBE_BUY_LAMPORTS = 12_000_000
PROBE_TARGET_COINS = 100
PROBE_LIQUID_SOL = 10
WINDOW_SECONDS = 6 * 3600
WINDOW_SLOTS = 54000
BUY_SLIPPAGE_BPS = 3000
SELL_SLIPPAGE_BPS = 10000


class GrindRider:
    """Stateful strategy; main.py feeds it one batch view at a time."""

    def __init__(self, caps, fees):
        self.max_open_positions = caps["max_open_positions"]
        self.max_order_bps = caps["max_order_bps_of_real_reserve"]
        self.max_orders_per_batch = caps["max_orders_per_batch"]
        self.protocol_bps = fees["protocol_bps_fallback"]
        self.creator_bps = fees["creator_bps_fallback"]
        self.tx_fee = fees["base_fee_lamports"] + fees["priority_fee_lamports"]
        self.curve_fee_bps = self.protocol_bps + self.creator_bps
        self.tape = {}
        self.pending_crossings = {}
        self.probed = set()
        self.probe_buy_mint = None
        self.probe_sell = None
        self.probe_round_trips = 0
        self.counter = 0

    def _next_id(self, prefix):
        self.counter += 1
        return "%s-%d" % (prefix, self.counter)

    def _close_value(self, tokens, curve):
        """Lamports recovered by selling tokens now, after curve and tx fees."""
        vt = curve["vt"]
        vq = curve["vq"]
        if tokens <= 0 or vt <= 0 or vq <= 0:
            return 0
        out = tokens * vq // (vt + tokens)
        out = out * (10000 - self.curve_fee_bps) // 10000
        return out - self.tx_fee

    def _price_above(self, curve, entry_vq, entry_vt):
        """True when the current quote-per-token price beats the entry price."""
        return curve["vq"] * entry_vt > entry_vq * curve["vt"]

    def _sized_buy(self, curve, want, cash, reserved_cash, exposure):
        """Buy size in lamports, capped by the order-size cap, cash and exposure."""
        cap = curve["real"] * self.max_order_bps // 10000
        size = want if want < cap else cap
        if size <= 0:
            return None
        room = MAX_EXPOSURE_LAMPORTS - exposure
        if size > room:
            size = room
        free = cash - reserved_cash - self.tx_fee
        if size > free:
            size = free
        if size <= 0:
            return None
        return size

    def _absorb_fills(self, fills, curves):
        """Fold this batch's fills into the tape and the probe bookkeeping."""
        for fill in fills:
            cid = fill.get("client_id", "")
            kind = cid.split("-", 1)[0]
            mint = fill.get("mint", "")
            if fill.get("status") != "filled":
                if kind == "ride":
                    tape = self.tape.get(mint)
                    if tape is not None:
                        tape["entered"] = False
                elif kind == "probe":
                    if self.probe_buy_mint == mint:
                        self.probe_buy_mint = None
                continue
            if kind == "ride":
                tape = self.tape.get(mint)
                if tape is not None:
                    curve = curves.get(mint)
                    tape["entry_slot"] = fill.get("slot")
                    if curve is not None:
                        tape["entry_vq"] = curve["vq"]
                        tape["entry_vt"] = curve["vt"]
            elif kind == "add":
                tape = self.tape.get(mint)
                if tape is not None:
                    tape["added"] = True
            elif kind == "probe":
                if self.probe_buy_mint == mint:
                    self.probe_buy_mint = None
                    self.probe_sell = (mint, int(fill.get("token_amount", 0)),
                                       fill.get("slot", 0))
            elif kind == "psell":
                if self.probe_sell is not None and self.probe_sell[0] == mint:
                    self.probe_sell = None
                    self.probed.add(mint)
                    self.probe_round_trips += 1

    def note_curve(self, mint, curve, slot):
        """Record one reserve observation; catch 30 SOL crossings as they happen.

        The tape is updated per observation, not per batch: a grind that
        crosses 30 SOL mid-batch and keeps climbing would otherwise look
        too old by the time the batch ends. The crossing only counts when
        its own age sits in the 20-90 slot window.
        """
        tape = self.tape.get(mint)
        threshold = RIDE_CROSS_SOL * LAMPORTS_PER_SOL
        if tape is None:
            born = curve.get("created_slot")
            if born is None:
                born = curve.get("first_seen_slot", slot)
            self.tape[mint] = {
                "born": born,
                "last_real": curve["real"],
                "entered": False,
                "added": False,
                "entry_slot": None,
                "entry_vq": None,
                "entry_vt": None,
            }
            return
        if (not tape["entered"] and mint not in self.pending_crossings
                and tape["last_real"] < threshold
                and curve["real"] >= threshold):
            age = slot - tape["born"]
            if RIDE_MIN_AGE_SLOTS <= age <= RIDE_MAX_AGE_SLOTS:
                self.pending_crossings[mint] = slot
        tape["last_real"] = curve["real"]

    def _has_pending(self, pending_mints, mint, side):
        for order in pending_mints.get(mint, ()): 
            if order.get("side") == side:
                return True
        return False

    def _buy_order(self, mint, quote, prefix):
        return {
            "side": "buy",
            "mint": mint,
            "quote_lamports": str(quote),
            "max_slippage_bps": BUY_SLIPPAGE_BPS,
            "client_id": self._next_id(prefix),
        }

    def _sell_order(self, mint, tokens, prefix):
        return {
            "side": "sell",
            "mint": mint,
            "token_amount": str(tokens),
            "max_slippage_bps": SELL_SLIPPAGE_BPS,
            "client_id": self._next_id(prefix),
        }

    def _desired_probes(self, view):
        """How many probe coins should be done by now, paced over the window."""
        block_time = view.get("block_time")
        start = view.get("start_block_time")
        if block_time is not None and start is not None:
            elapsed = block_time - start
            if elapsed <= 0:
                return 0
            if elapsed >= WINDOW_SECONDS:
                return PROBE_TARGET_COINS
            return PROBE_TARGET_COINS * elapsed // WINDOW_SECONDS
        slot = view.get("slot", 0)
        start_slot = view.get("start_slot", 0)
        elapsed_slots = slot - start_slot
        if elapsed_slots <= 0:
            return 0
        if elapsed_slots >= WINDOW_SLOTS:
            return PROBE_TARGET_COINS
        return PROBE_TARGET_COINS * elapsed_slots // WINDOW_SLOTS

    def _probe_eligible(self, mint, curve, positions, pending_mints):
        if curve["complete"]:
            return False
        if mint in positions or mint in self.probed:
            return False
        if mint in pending_mints:
            return False
        tape = self.tape.get(mint)
        if tape is not None and tape["entered"]:
            return False
        if curve["real"] < PROBE_LIQUID_SOL * LAMPORTS_PER_SOL:
            return False
        return True

    def decide(self, view):
        """One batch in, a list of order dicts out. Pure function of the view."""
        slot = view["slot"]
        curves = view["curves"]
        positions = view["positions"]
        pending = view["pending"]
        cash = view["cash"]

        self._absorb_fills(view["fills"], curves)

        pending_mints = {}
        for order in pending.values():
            pending_mints.setdefault(order["mint"], []).append(order)

        pending_buy_mints = set()
        for order in pending.values():
            if order.get("side") == "buy" and order["mint"] not in positions:
                pending_buy_mints.add(order["mint"])
        open_positions = len(positions) + len(pending_buy_mints)

        exposure = 0
        reserved_cash = 0
        for pos in positions.values():
            exposure += pos["cost"]
        for order in pending.values():
            if order.get("side") == "buy":
                exposure += int(order.get("quote_lamports", 0))
                reserved_cash += int(order.get("quote_lamports", 0)) + self.tx_fee

        orders = []
        sold = set()
        bought = set()

        # Exits: only the stop-loss and the 900-slot time cap, full position.
        for mint, pos in positions.items():
            curve = curves.get(mint)
            if curve is None or curve["complete"]:
                continue
            if self._has_pending(pending_mints, mint, "sell"):
                continue
            tape = self.tape.get(mint)
            if tape is not None and tape["entry_slot"] is not None:
                entry_slot = tape["entry_slot"]
            else:
                entry_slot = pos["seen_slot"]
            if slot - entry_slot >= TIME_CAP_SLOTS:
                orders.append(self._sell_order(mint, pos["tokens"], "exit"))
                sold.add(mint)
                continue
            close = self._close_value(pos["tokens"], curve)
            if close * STOP_LOSS_DEN < pos["cost"] * STOP_LOSS_NUM:
                orders.append(self._sell_order(mint, pos["tokens"], "exit"))
                sold.add(mint)

        # One pyramid add per ride: real SOL at 45, price above the entry.
        add_at = ADD_AT_SOL * LAMPORTS_PER_SOL
        for mint, pos in positions.items():
            curve = curves.get(mint)
            if curve is None or curve["complete"]:
                continue
            if mint in sold:
                continue
            tape = self.tape.get(mint)
            if tape is None or tape["added"] or tape["entry_vq"] is None:
                continue
            if self._has_pending(pending_mints, mint, "buy"):
                continue
            if curve["real"] < add_at:
                continue
            if not self._price_above(curve, tape["entry_vq"], tape["entry_vt"]):
                continue
            size = self._sized_buy(curve, ADD_BUY_LAMPORTS, cash,
                                   reserved_cash, exposure)
            if size is None:
                continue
            orders.append(self._buy_order(mint, size, "add"))
            bought.add(mint)
            reserved_cash += size + self.tx_fee
            exposure += size

        # Ride entries: crossings caught per event, age 20-90 slots at the
        # crossing itself; the batch reply is only the delivery mechanism.
        for mint in list(self.pending_crossings):
            if open_positions >= self.max_open_positions:
                break
            curve = curves.get(mint)
            if curve is None or curve["complete"]:
                del self.pending_crossings[mint]
                continue
            if slot - self.pending_crossings[mint] > RIDE_MAX_AGE_SLOTS:
                del self.pending_crossings[mint]
                continue
            tape = self.tape[mint]
            if tape["entered"] or mint in bought or mint in sold:
                del self.pending_crossings[mint]
                continue
            if mint in positions or self._has_pending(pending_mints, mint, "buy"):
                continue
            size = self._sized_buy(curve, RIDE_BUY_LAMPORTS, cash,
                                   reserved_cash, exposure)
            if size is None:
                continue
            orders.append(self._buy_order(mint, size, "ride"))
            tape["entered"] = True
            bought.add(mint)
            reserved_cash += size + self.tx_fee
            exposure += size
            open_positions += 1
            del self.pending_crossings[mint]

        # Probe sell: a filled probe buy is sold off in the next batch.
        if self.probe_sell is not None:
            mint, tokens, set_slot = self.probe_sell
            if mint not in sold and not self._has_pending(pending_mints, mint, "sell"):
                if mint in positions:
                    held = positions[mint]["tokens"]
                    if held > 0:
                        orders.append(self._sell_order(mint, held, "psell"))
                        sold.add(mint)
                elif slot > set_slot:
                    # The position vanished without our sell: the harness
                    # closed the curve, which ends this round trip.
                    self.probe_sell = None
                    self.probed.add(mint)
                    self.probe_round_trips += 1

        # Probe buy: one in flight, paced over the window toward 25 coins.
        desired = self._desired_probes(view)
        in_flight = (1 if self.probe_buy_mint is not None else 0)
        in_flight += (1 if self.probe_sell is not None else 0)
        if (self.probe_round_trips + in_flight < desired
                and self.probe_buy_mint is None and self.probe_sell is None
                and open_positions < self.max_open_positions):
            for mint, curve in curves.items():
                if mint in bought or mint in sold:
                    continue
                if not self._probe_eligible(mint, curve, positions, pending_mints):
                    continue
                size = self._sized_buy(curve, PROBE_BUY_LAMPORTS, cash,
                                       reserved_cash, exposure)
                if size is None:
                    continue
                orders.append(self._buy_order(mint, size, "probe"))
                self.probe_buy_mint = mint
                bought.add(mint)
                break

        return orders[:self.max_orders_per_batch]
