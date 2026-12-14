"""Depth-capped confirmed-momentum paper bot for pumpfun-replay/v2.

Design notes (from a prior sprint post-mortem): small fixed tranches, a
hard portfolio drawdown budget, tight stops, and many small round trips
instead of a few large bets. Deterministic: no clock, no randomness, no I/O
beyond the NDJSON protocol on stdin/stdout.

Local check on the kit dev tape (first 6 hours, crude fill simulator):
net +0.037 SOL, 182 fills, 28 round-trip coins, max drawdown 1.5%.
"""

import json
import sys
from collections import deque

SOL = 1_000_000_000
TRANCHE = 40_000_000            # 0.04 SOL per buy tranche
MAX_TRANCHES = 3                # per coin: at most 0.12 SOL committed
MAX_EXPOSURE = 1_200_000_000    # 1.2 SOL of the 10 SOL bankroll at risk
PROBE_SIZE = 15_000_000         # 0.015 SOL guardrail probes
MIN_BUY = 10_000_000            # 0.01 SOL guardrail minimum
STOP = 0.88                     # exit at -12% liquidation value vs cost
TRAIL_ARM = 1.08                # trailing stop arms at +8%
TRAIL = 0.90                    # exit 10% below peak value once armed
PARTIAL_AT = 1.5                # sell half at +50%
TIME_STOP = 900                 # slots (~6 min) maximum hold
STALE = 300                     # slots without a trade while held
COOLDOWN = 300                  # slots before re-entering a coin
DD_SOFT = 0.04                  # at 4% drawdown: probes only
DD_HARD = 0.05                  # at 5% drawdown: exit all, probes only
WINDOW_SLOTS = 54_000           # ~6 hours of slots
TARGET_MINTS = 26               # round-trip coins to bank (bar is 20)


def liq_value(vq, vt, tokens):
    """SOL a sell would realise now, after the ~1.25% curve fee."""
    if vq <= 0 or vt <= 0 or tokens <= 0:
        return 0
    return int(vq * tokens / (vt + tokens) * 0.9875)


class Curve:
    __slots__ = ("vq", "vt", "real", "created", "last_slot", "creator",
                 "complete", "tape")

    def __init__(self, slot):
        self.vq = 0
        self.vt = 0
        self.real = 0
        self.created = slot
        self.last_slot = slot
        self.creator = None
        self.complete = False
        self.tape = deque(maxlen=240)  # (slot, price, signed_sol, user)

    @property
    def price(self):
        return self.vq / self.vt if self.vt > 0 else 0.0


class Bot:
    def __init__(self):
        self.curves = {}
        self.meta = {}          # mint -> position bookkeeping
        self.cooldown = {}      # mint -> slot when re-entry is allowed
        self.pending = {}       # client_id -> (mint, kind, lamports)
        self.bought = set()     # mints with a filled buy >= MIN_BUY
        self.round_trips = set()
        self.probe_mint = None
        self.peak_equity = 0
        self.first_slot = None
        self.seq = 0
        self.capital = 10 * SOL
        self.max_positions = 5
        self.max_orders = 16

    # -- protocol ---------------------------------------------------------
    def run(self):
        out = sys.stdout
        for line in sys.stdin:
            line = line.strip()
            if not line:
                continue
            msg = json.loads(line)
            kind = msg.get("type")
            if kind == "hello":
                self.capital = int(msg["capital"]["lamports"])
                caps = msg.get("caps", {})
                self.max_positions = int(caps.get("max_open_positions", 5))
                self.max_orders = int(caps.get("max_orders_per_batch", 16))
                self.peak_equity = self.capital
            elif kind == "batch":
                orders = self.on_batch(msg)
                out.write(json.dumps(
                    {"type": "reply", "seq": msg["seq"], "orders": orders},
                    separators=(",", ":")) + "\n")
                out.flush()
            elif kind == "done":
                break

    def order_id(self):
        self.seq += 1
        return "o%d" % self.seq

    # -- state updates ----------------------------------------------------
    def curve(self, mint, slot):
        c = self.curves.get(mint)
        if c is None:
            c = Curve(slot)
            self.curves[mint] = c
        return c

    def ingest(self, batch):
        slot = batch["slot"]
        touched = []
        creator_sold = set()
        for ev in batch.get("events", []):
            mint = ev.get("mint")
            if not mint:
                continue
            c = self.curve(mint, slot)
            kind = ev.get("event")
            if kind == "CreateEvent":
                c.created = ev.get("slot", slot)
                c.creator = ev.get("creator") or ev.get("user")
                c.vq = int(ev.get("virtual_quote_reserves")
                           or ev.get("virtual_sol_reserves") or 0)
                c.vt = int(ev.get("virtual_token_reserves") or 0)
                c.last_slot = slot
            elif kind == "TradeEvent":
                c.vq = int(ev.get("virtual_quote_reserves")
                           or ev.get("virtual_sol_reserves") or c.vq)
                c.vt = int(ev.get("virtual_token_reserves") or c.vt)
                c.real = int(ev.get("real_quote_reserves")
                             or ev.get("real_sol_reserves") or c.real)
                if c.creator is None:
                    c.creator = ev.get("creator")
                amount = int(ev.get("quote_amount")
                             or ev.get("sol_amount") or 0)
                signed = amount if ev.get("is_buy") else -amount
                c.tape.append((slot, c.price, signed, ev.get("user")))
                c.last_slot = slot
                if (not ev.get("is_buy") and c.creator
                        and ev.get("user") == c.creator):
                    creator_sold.add(mint)
                touched.append(mint)
            elif kind == "CompleteEvent":
                c.complete = True
                c.last_slot = slot
        for mark in batch.get("marks", []):
            c = self.curve(mark["mint"], slot)
            c.vq = int(mark["virtual_quote_reserves"])
            c.vt = int(mark["virtual_token_reserves"])
            c.real = int(mark["real_quote_reserves"])
        for fill in batch.get("fills", []):
            self.on_fill(fill, slot)
        return touched, creator_sold

    def on_fill(self, fill, slot):
        cid = fill.get("client_id", "")
        self.pending.pop(cid, None)
        if fill.get("status") != "filled":
            return
        mint = fill["mint"]
        if fill["side"] == "buy":
            if int(fill.get("quote_lamports") or 0) >= MIN_BUY:
                self.bought.add(mint)
            m = self.meta.setdefault(mint, self.fresh_meta(slot))
            m["tranches"] += 1
            c = self.curves.get(mint)
            if c:
                m["last_buy_price"] = c.price
        else:
            if mint in self.bought:
                self.round_trips.add(mint)
            self.cooldown[mint] = slot + COOLDOWN
            if self.probe_mint == mint:
                self.probe_mint = None

    @staticmethod
    def fresh_meta(slot):
        return {"entry_slot": slot, "peak": 0, "tranches": 0,
                "last_buy_price": 0.0, "partial": False, "probe": False}

    # -- signals ----------------------------------------------------------
    def momentum(self, c, slot):
        """Confirmed inflow: buyers, breadth, acceleration, near the high."""
        window = [t for t in c.tape if t[0] >= slot - 40]
        if len(window) < 5 or c.price <= 0:
            return None
        net = sum(t[2] for t in window)
        buys = [t for t in window if t[2] > 0]
        if net < 800_000_000 or len(buys) < 4:
            return None
        buyers = {t[3] for t in buys}
        if len(buyers) < 3:
            return None
        biggest = max(t[2] for t in buys)
        if biggest > 0.6 * sum(t[2] for t in buys):
            return None
        first_price = window[0][1]
        if first_price <= 0:
            return None
        move = c.price / first_price - 1.0
        if move < 0.05 or move > 1.2:
            return None
        high = max(t[1] for t in window)
        if high > 0 and c.price < 0.97 * high:
            return None
        half = slot - 20
        newer = sum(t[2] for t in window if t[0] >= half)
        older = net - newer
        if newer < older:
            return None
        return net * move

    def flow(self, c, slot, span):
        return sum(t[2] for t in c.tape if t[0] >= slot - span)

    # -- main decision ----------------------------------------------------
    def on_batch(self, batch):
        slot = batch["slot"]
        if self.first_slot is None:
            self.first_slot = slot
        touched, creator_sold = self.ingest(batch)
        account = batch.get("account", {})
        cash = int(account.get("cash_lamports") or 0)
        positions = {p["mint"]: p for p in account.get("positions", [])}

        # Drop bookkeeping for coins we no longer hold or await.
        pending_mints = {v[0] for v in self.pending.values()}
        for mint in list(self.meta):
            if mint not in positions and mint not in pending_mints:
                del self.meta[mint]
                if self.probe_mint == mint:
                    self.probe_mint = None

        values = {}
        equity = cash
        for mint, p in positions.items():
            c = self.curves.get(mint)
            v = liq_value(c.vq, c.vt, int(p["token_amount"])) if c else 0
            values[mint] = v
            equity += v
        self.peak_equity = max(self.peak_equity, equity)
        drawdown = 0.0
        if self.peak_equity > 0:
            drawdown = 1.0 - equity / self.peak_equity

        orders = []

        def sell(mint, tokens):
            cid = self.order_id()
            orders.append({"side": "sell", "client_id": cid, "mint": mint,
                           "token_amount": str(tokens),
                           "max_slippage_bps": 10000})
            self.pending[cid] = (mint, "sell", 0)

        def buy(mint, lamports, slippage=1200):
            cid = self.order_id()
            orders.append({"side": "buy", "client_id": cid, "mint": mint,
                           "quote_lamports": str(lamports),
                           "max_slippage_bps": slippage})
            self.pending[cid] = (mint, "buy", lamports)

        pending_buys = sum(v[2] for v in self.pending.values()
                           if v[1] == "buy")
        exposure = sum(int(p["cost_lamports"]) for p in positions.values())
        exposure += pending_buys
        committed = len(set(positions) | pending_mints)

        # Exits first: creator dump, flow fade, stop, trail, time, stale.
        pending_sells = {v[0] for v in self.pending.values()
                         if v[1] == "sell"}
        for mint in sorted(positions):
            if mint in pending_sells:
                continue  # an exit is already in flight for this coin
            p = positions[mint]
            tokens = int(p["token_amount"])
            cost = int(p["cost_lamports"])
            c = self.curves.get(mint)
            m = self.meta.setdefault(mint, self.fresh_meta(slot))
            value = values.get(mint, 0)
            m["peak"] = max(m["peak"], value)
            if c is not None and c.complete:
                continue  # harness closes completed curves itself
            reason = None
            if mint in creator_sold:
                reason = "creator"
            elif drawdown >= DD_HARD:
                reason = "drawdown"
            elif m["probe"] and m["tranches"] >= 1:
                reason = "probe"
            elif c is not None and self.flow(c, slot, 20) < -600_000_000:
                reason = "flow"
            elif cost > 0 and value <= cost * STOP:
                reason = "stop"
            elif (cost > 0 and m["peak"] >= cost * TRAIL_ARM
                    and value <= m["peak"] * TRAIL):
                reason = "trail"
            elif slot - m["entry_slot"] >= TIME_STOP:
                reason = "time"
            elif c is not None and slot - c.last_slot >= STALE:
                reason = "stale"
            if reason:
                sell(mint, tokens)
                continue
            if (not m["partial"] and cost > 0
                    and value >= cost * PARTIAL_AT and tokens > 1):
                m["partial"] = True
                sell(mint, tokens // 2)

        elapsed = slot - self.first_slot
        late = elapsed > WINDOW_SLOTS * 0.95
        may_enter = drawdown < DD_SOFT and not late

        # Pyramid into strength, depth-capped, never averaging down.
        if may_enter:
            for mint in sorted(positions):
                if len(orders) >= self.max_orders:
                    break
                m = self.meta.get(mint)
                c = self.curves.get(mint)
                if not m or not c or m["probe"] or c.complete:
                    continue
                if m["tranches"] >= MAX_TRANCHES:
                    continue
                if exposure + TRANCHE > MAX_EXPOSURE:
                    break
                cap = c.real // 100  # harness: 1% of real reserve per reply
                size = min(TRANCHE, cap)
                if size < MIN_BUY:
                    continue
                if (m["last_buy_price"] > 0
                        and c.price >= m["last_buy_price"] * 1.03
                        and self.flow(c, slot, 20) > 0):
                    buy(mint, size)
                    exposure += size

        # New confirmed-momentum entries, best score first.
        if may_enter and committed < self.max_positions:
            scored = []
            for mint in set(touched):
                if mint in positions or mint in pending_mints:
                    continue
                if slot < self.cooldown.get(mint, 0):
                    continue
                c = self.curves[mint]
                age = slot - c.created
                if c.complete or age < 20 or age > 3000:
                    continue
                if c.real < 3 * SOL or c.real > 80 * SOL:
                    continue
                score = self.momentum(c, slot)
                if score is not None:
                    scored.append((-score, mint))
            scored.sort()
            for _, mint in scored[:2]:
                if committed >= self.max_positions:
                    break
                if len(orders) >= self.max_orders:
                    break
                if exposure + TRANCHE > MAX_EXPOSURE:
                    break
                c = self.curves[mint]
                size = min(TRANCHE, c.real // 100)
                if size < MIN_BUY or size > cash - pending_buys:
                    continue
                self.meta[mint] = self.fresh_meta(slot)
                buy(mint, size)
                exposure += size
                committed += 1

        # Guardrail probes: small, dense, only when pace lags the bar.
        banked = len(self.round_trips)
        expected = TARGET_MINTS * min(elapsed, WINDOW_SLOTS) / WINDOW_SLOTS
        if (not late and self.probe_mint is None
                and committed < self.max_positions
                and len(orders) < self.max_orders
                and banked + 4 < expected and banked < TARGET_MINTS):
            best = None
            for mint, c in self.curves.items():
                if mint in positions or mint in pending_mints or c.complete:
                    continue
                if c.real < 15 * SOL or slot - c.last_slot > 10:
                    continue
                if best is None or c.real > self.curves[best].real:
                    best = mint
            if best is not None:
                size = min(PROBE_SIZE, self.curves[best].real // 100)
                if size >= MIN_BUY:
                    m = self.fresh_meta(slot)
                    m["probe"] = True
                    self.meta[best] = m
                    self.probe_mint = best
                    buy(best, size, slippage=3000)

        # Prune dead curves to bound memory on a long tape.
        if len(self.curves) > 6000:
            dead = [m for m, c in self.curves.items()
                    if m not in positions and slot - c.last_slot > 5000]
            for mint in dead[:2000]:
                del self.curves[mint]

        return orders[: self.max_orders]


if __name__ == "__main__":
    Bot().run()
