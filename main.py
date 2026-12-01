"""Wire loop and state tracker for the GrindRider pump.fun bot.

Speaks agent-fun/replay/v2 over stdin/stdout, one JSON object per line.
The harness sends hello with the run config, then one batch per slot
group carrying events, marks, fills and an account snapshot, then done.
The bot answers every batch with one reply line holding its orders.
Diagnostics go to stderr only, never to stdout.

State tracked here: per-mint bonding curves, cash and positions from the
account snapshots, and pending orders by client id. All trading
decisions live in strategy.py.
"""

import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from strategy import GrindRider

LAMPORTS_PER_SOL = 1_000_000_000
MAX_U64 = (1 << 64) - 1


def log(message):
    print(message, file=sys.stderr, flush=True)


def _as_int(value, default=0):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


class Bot:
    def __init__(self):
        self.capital = 0
        self.caps = {
            "max_open_positions": 5,
            "max_order_bps_of_real_reserve": 100,
            "max_orders_per_batch": 16,
        }
        self.fees = {
            "protocol_bps_fallback": 95,
            "creator_bps_fallback": 30,
            "base_fee_lamports": 5000,
            "priority_fee_lamports": 100000,
        }
        self.latency_slots = 0
        self.strategy = None
        self.curves = {}
        self.positions = {}
        self.pending = {}
        self.cash = 0
        self.slot = 0
        self.start_slot = 0
        self.block_time = None
        self.start_block_time = None

    def on_hello(self, message):
        self.capital = _as_int(message.get("capital", {}).get("lamports"))
        caps = message.get("caps", {})
        self.caps = {
            "max_open_positions": int(caps.get("max_open_positions", 5)),
            "max_order_bps_of_real_reserve": int(
                caps.get("max_order_bps_of_real_reserve", 100)),
            "max_orders_per_batch": int(caps.get("max_orders_per_batch", 16)),
        }
        fees = message.get("fees", {})
        self.fees = {
            "protocol_bps_fallback": int(fees.get("protocol_bps_fallback", 95)),
            "creator_bps_fallback": int(fees.get("creator_bps_fallback", 30)),
            "base_fee_lamports": _as_int(fees.get("base_fee_lamports")),
            "priority_fee_lamports": _as_int(fees.get("priority_fee_lamports")),
        }
        self.latency_slots = int(message.get("latency_slots", 0))
        self.strategy = GrindRider(self.caps, self.fees)
        log("hello: capital=%d caps=%r fees=%r"
            % (self.capital, self.caps, self.fees))

    def _curve(self, mint, slot):
        curve = self.curves.get(mint)
        if curve is None:
            curve = {
                "vt": 0,
                "vq": 0,
                "real": 0,
                "created_slot": None,
                "first_seen_slot": slot,
                "complete": False,
            }
            self.curves[mint] = curve
        return curve

    def _note_block_time(self, value):
        if value is None:
            return
        value = int(value)
        if self.block_time is None or value > self.block_time:
            self.block_time = value
        if self.start_block_time is None:
            self.start_block_time = value

    def _reserves(self, event, quote_key, sol_key, default):
        value = event.get(quote_key)
        if value is None:
            value = event.get(sol_key)
        return _as_int(value, default)

    def _note_curve(self, mint, slot):
        if self.strategy is not None:
            curve = self.curves.get(mint)
            if curve is not None:
                self.strategy.note_curve(mint, curve, slot)

    def _apply_event(self, event, slot):
        kind = event.get("event")
        mint = event.get("mint")
        if not mint:
            return
        self._note_block_time(event.get("block_time"))
        event_slot = event.get("slot", slot)
        if kind == "CreateEvent":
            curve = self._curve(mint, event_slot)
            curve["created_slot"] = event_slot
            curve["vt"] = _as_int(event.get("virtual_token_reserves"),
                                  curve["vt"])
            curve["vq"] = self._reserves(event, "virtual_quote_reserves",
                                         "virtual_sol_reserves", curve["vq"])
        elif kind == "TradeEvent":
            curve = self._curve(mint, event_slot)
            curve["vt"] = _as_int(event.get("virtual_token_reserves"),
                                  curve["vt"])
            curve["vq"] = self._reserves(event, "virtual_quote_reserves",
                                         "virtual_sol_reserves", curve["vq"])
            curve["real"] = self._reserves(event, "real_quote_reserves",
                                           "real_sol_reserves", curve["real"])
        elif kind == "CompleteEvent":
            curve = self._curve(mint, event_slot)
            curve["complete"] = True
        self._note_curve(mint, event_slot)

    def _apply_mark(self, mark, slot):
        mint = mark.get("mint")
        if not mint:
            return
        curve = self._curve(mint, mark.get("slot", slot))
        curve["vt"] = _as_int(mark.get("virtual_token_reserves"), curve["vt"])
        curve["vq"] = _as_int(mark.get("virtual_quote_reserves"), curve["vq"])
        curve["real"] = _as_int(mark.get("real_quote_reserves"), curve["real"])
        self._note_curve(mint, mark.get("slot", slot))

    def _apply_fills(self, fills):
        for fill in fills:
            self.pending.pop(fill.get("client_id", ""), None)

    def _apply_account(self, account, slot):
        self.cash = _as_int(account.get("cash_lamports"))
        fresh = {}
        for pos in account.get("positions", []):
            mint = pos.get("mint")
            if not mint:
                continue
            old = self.positions.get(mint)
            fresh[mint] = {
                "tokens": _as_int(pos.get("token_amount")),
                "cost": _as_int(pos.get("cost_lamports")),
                "seen_slot": old["seen_slot"] if old else slot,
            }
        self.positions = fresh

    def on_batch(self, message):
        seq = message.get("seq", 0)
        self.slot = int(message.get("slot", self.slot))
        if not self.start_slot:
            self.start_slot = self.slot
        for event in message.get("events", []):
            self._apply_event(event, self.slot)
        for mark in message.get("marks", []):
            self._apply_mark(mark, self.slot)
        self._apply_fills(message.get("fills", []))
        self._apply_account(message.get("account", {}), self.slot)
        view = {
            "slot": self.slot,
            "start_slot": self.start_slot,
            "block_time": self.block_time,
            "start_block_time": self.start_block_time,
            "cash": self.cash,
            "positions": self.positions,
            "curves": self.curves,
            "pending": self.pending,
            "fills": message.get("fills", []),
            "caps": self.caps,
            "fees": self.fees,
        }
        orders = self.strategy.decide(view) if self.strategy else []
        orders = self._validate(orders, seq)
        for order in orders:
            self.pending[order["client_id"]] = order
        return {"type": "reply", "seq": seq, "orders": orders}

    def _validate(self, orders, seq):
        """Keep only well-formed orders: u64 amounts, unique ids, batch cap."""
        clean = []
        seen = set()
        limit = self.caps["max_orders_per_batch"]
        for order in orders:
            if len(clean) >= limit:
                log("batch %s: dropping order over max_orders_per_batch" % seq)
                break
            cid = order.get("client_id", "")
            if not cid or cid in seen:
                continue
            seen.add(cid)
            side = order.get("side")
            if side == "buy":
                amount = _as_int(order.get("quote_lamports"), -1)
                if amount <= 0 or amount > MAX_U64:
                    continue
                clean.append({
                    "side": "buy",
                    "client_id": cid,
                    "mint": order["mint"],
                    "quote_lamports": str(amount),
                    "max_slippage_bps": int(order.get("max_slippage_bps", 3000)),
                })
            elif side == "sell":
                amount = _as_int(order.get("token_amount"), -1)
                if amount <= 0 or amount > MAX_U64:
                    continue
                clean.append({
                    "side": "sell",
                    "client_id": cid,
                    "mint": order["mint"],
                    "token_amount": str(amount),
                    "max_slippage_bps": int(order.get("max_slippage_bps", 10000)),
                })
        return clean


def main():
    bot = Bot()
    while True:
        line = sys.stdin.readline()
        if not line:
            break
        line = line.strip()
        if not line:
            continue
        try:
            message = json.loads(line)
        except ValueError:
            log("ignoring unparsable line")
            continue
        kind = message.get("type")
        if kind == "hello":
            bot.on_hello(message)
        elif kind == "batch":
            reply = bot.on_batch(message)
            sys.stdout.write(json.dumps(reply) + "\n")
            sys.stdout.flush()
        elif kind == "done":
            log("done: %s" % message.get("reason"))
            break
        else:
            log("ignoring unknown message type %r" % kind)


if __name__ == "__main__":
    main()
