"""GrindRider entrypoint: slow-grind pump.fun paper trading bot.

Speaks agent-fun/replay/v2 on stdin/stdout. The grader launches
``python3 -P -s main.py`` with PYTHONHASHSEED=0; -P keeps this directory off
sys.path, so the strategy module is added explicitly below.

The harness sends ``hello``, then one ``batch`` per slot, then ``done``. Every
batch gets exactly one ``reply`` echoing its seq. All amounts are u64 decimal
strings; diagnostics go to stderr only. Trading decisions live in strategy.py;
this module only handles the wire protocol and the bot's view of the world
(account, positions, curve reserves, orders still in flight).
"""

import json
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import strategy  # noqa: E402

PROTOCOL = "agent-fun/replay/v2"
MAX_IN_LINE = 1_048_576
MAX_OUT_LINE = 65_536
LAMPORTS_PER_SOL = 1_000_000_000

_PUBKEY = re.compile(r"[1-9A-HJ-NP-Za-km-z]{32,44}")
_U64 = re.compile(r"0|[1-9][0-9]{0,19}")
_CLIENT_ID = re.compile(r"[A-Za-z0-9-][A-Za-z0-9_-]{0,63}")
_BUY_KEYS = ("side", "client_id", "mint", "quote_lamports", "max_slippage_bps")
_SELL_KEYS = ("side", "client_id", "mint", "token_amount", "max_slippage_bps")


class ProtocolError(Exception):
    """The harness sent something this bot cannot follow."""


class OrderError(Exception):
    """The strategy returned something the harness would reject."""


class Curve:
    """A bonding curve's latest known reserves (all ints, lamports)."""

    __slots__ = ("mint", "created_slot", "virtual_token_reserves",
                 "virtual_quote_reserves", "real_token_reserves",
                 "real_quote_reserves", "reserves_slot", "trades", "complete")

    def __init__(self, mint, created_slot, slot):
        self.mint = mint
        self.created_slot = created_slot
        self.virtual_token_reserves = 0
        self.virtual_quote_reserves = 0
        self.real_token_reserves = 0
        self.real_quote_reserves = 0
        self.reserves_slot = slot
        self.trades = 0
        self.complete = False


class Holding:
    """A held position, as the latest account reports it."""

    __slots__ = ("token_amount", "cost_lamports")

    def __init__(self, token_amount, cost_lamports):
        self.token_amount = token_amount
        self.cost_lamports = cost_lamports


class PendingOrder:
    """An order sent, not yet reported back in a fill."""

    __slots__ = ("order", "seq", "decided_slot")

    def __init__(self, order, seq, decided_slot):
        self.order = order
        self.seq = seq
        self.decided_slot = decided_slot


class State:
    """Everything the strategy knows, refreshed before each callback."""

    def __init__(self, hello):
        self.hello = hello
        self.seq = -1
        self.slot = -1
        self.account = {"cash_lamports": hello["capital"]["lamports"], "positions": []}
        self.cash = int(hello["capital"]["lamports"])
        self.positions = {}
        self.curves = {}
        self.pending = {}
        self._used = set()
        self._next = 1

    def client_id(self):
        """A fresh client id (o1, o2, ...), never reused in this run."""
        while True:
            cid = "o%d" % self._next
            self._next += 1
            if cid not in self._used:
                self._used.add(cid)
                return cid

    def tx_fee_lamports(self):
        """Base + priority fee every sent order pays, filled or not."""
        fees = self.hello["fees"]
        return int(fees["base_fee_lamports"]) + int(fees["priority_fee_lamports"])

    def max_buy_lamports(self, mint):
        """Size cap on this mint now: the most this batch's buys on it may
        spend together; 0 when unknown or complete."""
        curve = self.curves.get(mint)
        if curve is None or curve.complete:
            return 0
        return curve.real_quote_reserves * self.hello["caps"]["max_order_bps_of_real_reserve"] // 10000

    def committed_position_count(self):
        """Mints held plus mints with a buy pending: counts against the
        max-open-positions cap."""
        mints = set(self.positions)
        for pending in self.pending.values():
            if pending.order["side"] == "buy":
                mints.add(pending.order["mint"])
        return len(mints)

    def free_cash_lamports(self):
        """Cash minus what pending orders will take if they fill."""
        tx = self.tx_fee_lamports()
        free = self.cash
        for pending in self.pending.values():
            free -= tx
            if pending.order["side"] == "buy":
                free -= int(pending.order["quote_lamports"])
        return free

    def apply_batch(self, batch):
        """Fold a batch in: fills, account, marks, then events, in that order."""
        self.seq = batch["seq"]
        self.slot = batch["slot"]
        for fill in batch["fills"]:
            self.pending.pop(fill["client_id"], None)
        self._set_account(batch["account"])
        for mark in batch["marks"]:
            curve = self.curves.get(mark["mint"])
            if curve is not None and mark["slot"] < curve.reserves_slot:
                continue
            if curve is None:
                curve = Curve(mark["mint"], None, mark["slot"])
                self.curves[mark["mint"]] = curve
            curve.virtual_token_reserves = int(mark["virtual_token_reserves"])
            curve.virtual_quote_reserves = int(mark["virtual_quote_reserves"])
            curve.real_token_reserves = int(mark["real_token_reserves"])
            curve.real_quote_reserves = int(mark["real_quote_reserves"])
            curve.reserves_slot = mark["slot"]
        for event in batch["events"]:
            kind = event["event"]
            if kind == "CreateEvent":
                curve = Curve(event["mint"], event["slot"], event["slot"])
                self.curves[event["mint"]] = curve
                curve.virtual_token_reserves = int(event["virtual_token_reserves"])
                curve.virtual_quote_reserves = int(event["virtual_quote_reserves"])
                curve.real_token_reserves = int(event["real_token_reserves"])
                curve.real_quote_reserves = 0
            elif kind == "TradeEvent":
                curve = self.curves.get(event["mint"])
                if curve is None:
                    curve = Curve(event["mint"], None, event["slot"])
                    self.curves[event["mint"]] = curve
                curve.virtual_token_reserves = int(event["virtual_token_reserves"])
                curve.virtual_quote_reserves = int(event["virtual_quote_reserves"])
                curve.real_token_reserves = int(event["real_token_reserves"])
                curve.real_quote_reserves = int(event["real_quote_reserves"])
                curve.reserves_slot = event["slot"]
                curve.trades += 1
            else:  # CompleteEvent
                curve = self.curves.get(event["mint"])
                if curve is None:
                    curve = Curve(event["mint"], None, event["slot"])
                    self.curves[event["mint"]] = curve
                curve.complete = True

    def apply_done(self, done):
        """Fold the final account in."""
        self.seq = done["seq"]
        self._set_account(done["account"])

    def _set_account(self, account):
        self.account = account
        self.cash = int(account["cash_lamports"])
        self.positions = {}
        for position in account["positions"]:
            tokens = int(position["token_amount"])
            if tokens > 0:
                self.positions[position["mint"]] = Holding(
                    tokens, int(position["cost_lamports"]))

    def record_orders(self, orders):
        """Record orders as sent on the current batch."""
        for order in orders:
            self._used.add(order["client_id"])
            self.pending[order["client_id"]] = PendingOrder(
                order, self.seq, self.slot)


def _describe(value):
    if isinstance(value, str):
        return json.dumps(value if len(value) <= 80 else value[:77] + "...")
    if value is None or isinstance(value, (bool, int, float)):
        return repr(value)
    return "a %s" % type(value).__name__


def _to_u64(value, what="amount"):
    """An amount (int or u64 decimal string) as a canonical u64 decimal string."""
    number = None
    if type(value) is int:
        number = value
    elif isinstance(value, str) and _U64.fullmatch(value):
        number = int(value)
    if number is None or number < 0 or number > 2**64 - 1:
        raise OrderError("%s must be a u64 (int or decimal string), got %s"
                         % (what, _describe(value)))
    return str(number)


def _check_order(value, where):
    """Validate one order the strategy returned; returns its wire form."""
    if not isinstance(value, dict):
        raise OrderError("%s: expected an order dict, got %s" % (where, _describe(value)))
    side = value.get("side")
    if side not in ("buy", "sell"):
        raise OrderError('%s: side must be "buy" or "sell", got %s' % (where, _describe(side)))
    allowed = _BUY_KEYS if side == "buy" else _SELL_KEYS
    for key in value:
        if key not in allowed:
            raise OrderError("%s: unknown key %s on a %s order" % (where, _describe(key), side))
    mint = value.get("mint")
    if not isinstance(mint, str) or not _PUBKEY.fullmatch(mint):
        raise OrderError("%s: mint must be a base58 address, got %s" % (where, _describe(mint)))
    amount_key = "quote_lamports" if side == "buy" else "token_amount"
    amount = _to_u64(value.get(amount_key), "%s: %s" % (where, amount_key))
    bps = value.get("max_slippage_bps")
    if type(bps) is not int or not 0 <= bps <= 10_000:
        raise OrderError("%s: max_slippage_bps must be an int 0..10000, got %s"
                         % (where, _describe(bps)))
    client_id = value.get("client_id")
    if client_id is not None and (
            not isinstance(client_id, str) or not _CLIENT_ID.fullmatch(client_id)):
        raise OrderError(
            "%s: client_id must be 1-64 of [A-Za-z0-9_-] not starting with _ "
            "(reserved for the harness's closes), got %s" % (where, _describe(client_id)))
    return {"side": side, "client_id": client_id, "mint": mint,
            "amount": amount, "max_slippage_bps": bps}


def _to_orders(state, result):
    """Validate what on_batch returned and turn it into wire orders."""
    if result is None:
        return []
    if not isinstance(result, (list, tuple)):
        raise OrderError("batch %s: on_batch must return a list of orders, got %s"
                         % (state.seq, _describe(result)))
    cap = state.hello["caps"]["max_orders_per_batch"]
    if len(result) > cap:
        raise OrderError(
            "batch %s: on_batch returned %d orders, over "
            "hello.caps.max_orders_per_batch (%s)" % (state.seq, len(result), cap))
    checked = [_check_order(order, "batch %s order %d" % (state.seq, i))
               for i, order in enumerate(result)]
    taken = {order["client_id"] for order in checked if order["client_id"] is not None}
    orders = []
    for order in checked:
        client_id = order["client_id"]
        if client_id is None:
            while True:
                client_id = state.client_id()
                if client_id not in taken:
                    break
        taken.add(client_id)
        amount_key = "quote_lamports" if order["side"] == "buy" else "token_amount"
        orders.append({"side": order["side"], "client_id": client_id,
                       "mint": order["mint"], amount_key: order["amount"],
                       "max_slippage_bps": order["max_slippage_bps"]})
    return orders


def _read_lines(stream):
    """Yield the lines of a binary stream as strict UTF-8 (no trailing newline)."""
    line_no = 0
    while True:
        raw = stream.readline(MAX_IN_LINE + 1)
        if not raw:
            return
        line_no += 1
        if raw.endswith(b"\n"):
            raw = raw[:-1]
        elif len(raw) > MAX_IN_LINE:
            raise ProtocolError("input line %d is over %d bytes" % (line_no, MAX_IN_LINE))
        if raw.endswith(b"\r"):
            raw = raw[:-1]
        try:
            yield raw.decode("utf-8")
        except UnicodeDecodeError:
            raise ProtocolError("input line %d is not valid UTF-8" % line_no) from None


def run():
    """Speak agent-fun/replay/v2 on stdin/stdout until done, then stop."""
    bot = strategy.create()
    state = None
    batches = 0
    line_no = 0
    for line in _read_lines(sys.stdin.buffer):
        line_no += 1
        if not line.strip():
            continue
        try:
            message = json.loads(line)
        except ValueError:
            raise ProtocolError("input line %d is not JSON" % line_no) from None
        kind = message.get("type") if isinstance(message, dict) else None
        if kind == "hello":
            if state is not None:
                raise ProtocolError("input line %d: a second hello" % line_no)
            if message.get("protocol") != PROTOCOL:
                raise ProtocolError(
                    "the harness speaks %s; this bot speaks %s"
                    % (_describe(message.get("protocol")), PROTOCOL))
            state = State(message)
        elif kind == "batch":
            if state is None:
                raise ProtocolError("input line %d: a batch before hello" % line_no)
            if (type(message.get("seq")) is not int or type(message.get("slot")) is not int
                    or not isinstance(message.get("events"), list)
                    or not isinstance(message.get("marks"), list)
                    or not isinstance(message.get("fills"), list)
                    or not isinstance(message.get("account"), dict)):
                raise ProtocolError("input line %d: malformed batch" % line_no)
            state.apply_batch(message)
            orders = _to_orders(state, bot.on_batch(state, message))
            text = json.dumps({"type": "reply", "seq": message["seq"], "orders": orders},
                              separators=(",", ":"), ensure_ascii=False)
            if len(text.encode("utf-8")) > MAX_OUT_LINE:
                raise OrderError("batch %s: the reply is over %d bytes; send fewer orders"
                                 % (message["seq"], MAX_OUT_LINE))
            state.record_orders(orders)
            sys.stdout.write(text + "\n")
            sys.stdout.flush()
            batches += 1
        elif kind == "done":
            if state is None:
                raise ProtocolError("input line %d: done before hello" % line_no)
            state.apply_done(message)
            cash_sol = state.cash / LAMPORTS_PER_SOL
            print("[grind-rider] done after %d batches: final cash %.6f SOL, "
                  "open positions %d" % (batches, cash_sol, len(state.positions)),
                  file=sys.stderr)
            return
        else:
            raise ProtocolError("input line %d: unknown message type %s"
                                % (line_no, _describe(kind)))
    if state is None:
        raise ProtocolError("input ended before hello")
    raise ProtocolError("input ended before done (after %d batches)" % batches)


if __name__ == "__main__":
    run()
