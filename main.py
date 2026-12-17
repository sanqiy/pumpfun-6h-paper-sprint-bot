"""Pump.fun 6h paper sprint bot: traction-confirmed momentum.

Most new pump.fun coins die within minutes, so this bot never buys
on creation. It watches each curve's real SOL reserves (the honest
signal of money actually committed) and buys only when three things
line up: reserves have reached at least 6 SOL, they grew at least
25% over the recent observations, and at least 8 trades have printed
(real breadth, not one wallet). Stake is 0.5 SOL, trimmed to 95% of
the per-order cap (1% of real reserves), at most 5 positions.

Exits are reserve-based too: sell everything if reserves fall 30%
from their post-entry peak (the crowd is leaving), if the position
is worth double its cost at the curve price (bank it), or if a
CompleteEvent arrives. Deterministic; no clock, no randomness.

Wire format (replay/v2): hello/batch/done JSON lines in, one reply
line per batch out, orders carrying mint + lamports/token amounts.
"""
import json
import sys
from collections import deque

SOL = 1_000_000_000
STAKE = SOL // 2
MIN_RESERVE = 6 * SOL
MIN_TRADES = 10  # revision: two more confirming trades before staking
GROWTH = 1.25
PEAK_DROP = 0.70
BUY_SLIP, SELL_SLIP = 1500, 2500


class Curve:
    __slots__ = ("reserves", "history", "trades", "complete", "vq", "vt")

    def __init__(self):
        self.reserves = 0
        self.history = deque(maxlen=24)
        self.trades = 0
        self.complete = False
        self.vq = 0
        self.vt = 0


class SprintBot:
    def __init__(self, hello):
        self.caps = hello.get("caps", {})
        self.curves = {}
        self.peak = {}
        self.bought = set()
        self.n = 0

    def cid(self):
        self.n += 1
        return f"s{self.n}"

    def curve(self, mint):
        c = self.curves.get(mint)
        if c is None:
            c = self.curves[mint] = Curve()
        return c

    def observe(self, batch):
        for e in batch.get("events", []):
            mint = e.get("mint")
            if not mint:
                continue
            c = self.curve(mint)
            kind = e.get("event")
            if kind == "CompleteEvent":
                c.complete = True
                continue
            if "virtual_quote_reserves" in e:
                c.vq = int(e["virtual_quote_reserves"])
            if "virtual_token_reserves" in e:
                c.vt = int(e["virtual_token_reserves"])
            if "real_quote_reserves" in e:
                c.reserves = int(e["real_quote_reserves"])
                c.history.append(c.reserves)
            if kind == "TradeEvent":
                c.trades += 1
        for m in batch.get("marks", []):
            mint = m.get("mint")
            if mint and "real_quote_reserves" in m:
                c = self.curve(mint)
                c.reserves = int(m["real_quote_reserves"])

    def decide(self, batch):
        self.observe(batch)
        acct = batch.get("account", {})
        cash = int(acct.get("cash_lamports", 0))
        held = {p["mint"]: p for p in acct.get("positions", [])
                if int(p.get("token_amount", 0)) > 0}
        max_orders = int(self.caps.get("max_orders_per_batch", 16))
        max_pos = int(self.caps.get("max_open_positions", 5))
        cap_bps = int(self.caps.get("max_order_bps_of_real_reserve", 100))
        orders = []

        # Exits first.
        for mint, pos in list(held.items()):
            c = self.curves.get(mint)
            if c is None:
                continue
            self.peak[mint] = max(self.peak.get(mint, c.reserves), c.reserves)
            cost = int(pos.get("cost_lamports", 0))
            # Curve-price value in lamports: raw token amount times the
            # virtual-reserve price (vq lamports per vt raw tokens).
            value = int(pos["token_amount"]) * c.vq // c.vt if c.vt else 0
            leaving = self.peak[mint] > 0 and c.reserves <= self.peak[mint] * PEAK_DROP
            doubled = cost > 0 and value >= cost * 2
            if c.complete or leaving or doubled:
                if len(orders) < max_orders:
                    orders.append({"side": "sell", "client_id": self.cid(), "mint": mint,
                                   "token_amount": str(pos["token_amount"]),
                                   "max_slippage_bps": SELL_SLIP})
                del held[mint]
                self.peak.pop(mint, None)

        # Entries: traction + growth + breadth, strongest growth first.
        cands = []
        for mint, c in self.curves.items():
            if mint in held or mint in self.bought or c.complete:
                continue
            if c.reserves < MIN_RESERVE or c.trades < MIN_TRADES or len(c.history) < 4:
                continue
            base = c.history[0]
            if base > 0 and c.reserves >= base * GROWTH:
                cands.append((c.reserves / base, mint))
        cands.sort(key=lambda t: (-t[0], t[1]))
        for _, mint in cands:
            if len(orders) >= max_orders or len(held) >= max_pos:
                break
            c = self.curves[mint]
            cap = c.reserves * cap_bps // 10_000
            stake = min(STAKE, cap * 95 // 100)
            if stake < SOL // 200 or cash < stake + 200_000:
                continue
            orders.append({"side": "buy", "client_id": self.cid(), "mint": mint,
                           "quote_lamports": str(stake), "max_slippage_bps": BUY_SLIP})
            self.bought.add(mint)
            self.peak[mint] = c.reserves
            cash -= stake + 200_000
            held[mint] = {"mint": mint, "token_amount": "1", "cost_lamports": str(stake)}
        return orders[:max_orders]


def main():
    bot = None
    for raw in sys.stdin:
        raw = raw.strip()
        if not raw:
            continue
        msg = json.loads(raw)
        if msg.get("type") == "hello":
            bot = SprintBot(msg)
        elif msg.get("type") == "batch" and bot is not None:
            sys.stdout.write(json.dumps(
                {"type": "reply", "seq": msg["seq"], "orders": bot.decide(msg)},
                separators=(",", ":")) + "\n")
            sys.stdout.flush()
        elif msg.get("type") == "done":
            return


if __name__ == "__main__":
    main()
