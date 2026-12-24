"""Velocity-shelf paper trader for the pumpfun-replay/v2 harness.

Protocol: read the hello line, then answer every batch (one per slot) with
one reply line holding orders. The signal is launch velocity: a young coin
whose real quote reserves reach a threshold within its first slots, bought
by many distinct wallets while the creator is not dumping, has crowd inflow
behind it. Entries are sized at the per-reply cap (1% of real reserves),
pyramided in small adds while price holds above average cost, and exited
mechanically: take profit +12%, stop -10%, or a time stop. Fast mechanical
exits matter because most launches die; the edge is harvesting the first
crowd wave, not holding for graduation.
"""

import json
import sys
from collections import deque

SOL = 1_000_000_000
VEL_AGE = 60            # slots since CreateEvent
VEL_REAL = 12 * SOL     # real reserves that prove crowd inflow
VEL_REAL_LOOSE = 8 * SOL
VEL_BUYERS = 10         # distinct buyers seen so far
CREATOR_SELL_MAX = 1 * SOL
STAKE = 600_000_000
ADD_STAKE = 500_000_000
ADD_GAP = 50            # slots between pyramiding adds
MAX_ADDS = 8
MAX_COST = 3 * SOL
TAKE_PROFIT = 0.12
STOP_LOSS = 0.10
TIME_STOP = 600         # slots; exit if still below +5%
HARD_TIME = 1500
BUY_SLIPPAGE_BPS = 600
SELL_SLIPPAGE_BPS = 3000
COOLDOWN = 3000         # slots before re-entering the same mint


class Mint:
    __slots__ = ("created", "creator", "vq", "vt", "real", "complete",
                 "buyers", "creator_sell", "entered", "hist")

    def __init__(self, slot, creator):
        self.created = slot
        self.creator = creator
        self.vq = 30 * SOL
        self.vt = 1073 * 10 ** 12
        self.real = 0
        self.complete = False
        self.buyers = set()
        self.creator_sell = 0
        self.entered = -10 ** 9
        self.hist = deque()

    def price(self):
        return self.vq / self.vt if self.vt else 0.0


class Bot:
    def __init__(self, hello):
        self.caps = hello["caps"]
        self.cash = int(hello["capital"]["lamports"])
        self.mints = {}
        self.positions = {}   # mint -> [tokens, cost]
        self.meta = {}        # mint -> dict(entry_slot, adds, last_add)
        self.pending_buy = set()
        self.pending_sell = set()
        self.traded = set()
        self.first_slot = None
        self.seq = 0

    def apply(self, batch):
        slot = batch["slot"]
        if self.first_slot is None:
            self.first_slot = slot
        for fill in batch["fills"]:
            mint = fill["mint"]
            self.pending_buy.discard(mint)
            self.pending_sell.discard(mint)
            if fill["status"] == "filled":
                self.traded.add(mint)
                if fill["side"] == "buy" and mint not in self.meta:
                    self.meta[mint] = {"entry_slot": slot, "adds": 0,
                                       "last_add": slot}
        account = batch["account"]
        self.cash = int(account["cash_lamports"])
        self.positions = {}
        for pos in account["positions"]:
            tokens = int(pos["token_amount"])
            if tokens > 0:
                self.positions[pos["mint"]] = [tokens,
                                               int(pos["cost_lamports"])]
        for mint in list(self.meta):
            if mint not in self.positions and mint not in self.pending_buy:
                del self.meta[mint]
        for mark in batch["marks"]:
            mint = self.mints.get(mark["mint"])
            if mint is None:
                mint = self.mints[mark["mint"]] = Mint(mark["slot"], None)
            mint.vq = int(mark["virtual_quote_reserves"])
            mint.vt = int(mark["virtual_token_reserves"])
            mint.real = int(mark["real_quote_reserves"])
        for event in batch["events"]:
            self.on_event(event)

    def on_event(self, event):
        slot = event["slot"]
        mint = self.mints.get(event["mint"])
        if mint is None:
            mint = self.mints[event["mint"]] = Mint(slot,
                                                    event.get("creator"))
        kind = event["event"]
        if kind == "CreateEvent":
            mint.created = slot
            mint.creator = event.get("creator")
            mint.vq = int(event["virtual_quote_reserves"])
            mint.vt = int(event["virtual_token_reserves"])
            mint.real = 0
        elif kind == "TradeEvent":
            mint.vq = int(event["virtual_quote_reserves"])
            mint.vt = int(event["virtual_token_reserves"])
            mint.real = int(event["real_quote_reserves"])
            amount = int(event["quote_amount"])
            mint.hist.append((slot, event["is_buy"], amount))
            while mint.hist and mint.hist[0][0] < slot - 400:
                mint.hist.popleft()
            if event["is_buy"]:
                mint.buyers.add(event["user"])
            elif event["user"] == mint.creator:
                mint.creator_sell += amount
        else:
            mint.complete = True

    def flow_ratio(self, mint, slot):
        buy = sell = 0
        for seen_slot, is_buy, amount in mint.hist:
            if seen_slot < slot - 200:
                continue
            if is_buy:
                buy += amount
            else:
                sell += amount
        return buy / (sell + SOL // 10)

    def decide(self, slot):
        orders = []
        # Mechanical exits first: they free position slots for new waves.
        for mint_id, (tokens, cost) in list(self.positions.items()):
            mint = self.mints.get(mint_id)
            if mint is None or mint.complete or mint_id in self.pending_sell:
                continue
            if tokens <= 0 or cost <= 0:
                continue
            ret = mint.price() / (cost / tokens) - 1.0
            meta = self.meta.get(mint_id, {"entry_slot": slot})
            age = slot - meta["entry_slot"]
            if (ret >= TAKE_PROFIT or ret <= -STOP_LOSS
                    or (age > TIME_STOP and ret < 0.05)
                    or age > HARD_TIME):
                orders.append({"side": "sell", "mint": mint_id,
                               "token_amount": str(tokens),
                               "max_slippage_bps": SELL_SLIPPAGE_BPS})
                self.pending_sell.add(mint_id)
        # Entries and pyramiding adds, strongest reserves first.
        elapsed = slot - (self.first_slot or slot)
        threshold = VEL_REAL
        if elapsed > 25000 and len(self.traded) < 25:
            threshold = VEL_REAL_LOOSE
        candidates = []
        for mint_id, mint in self.mints.items():
            if mint.complete:
                continue
            if mint_id not in self.positions \
                    and slot - mint.entered < COOLDOWN:
                continue
            if mint_id in self.positions:
                meta = self.meta.get(mint_id)
                tokens, cost = self.positions[mint_id]
                if meta is None or meta["adds"] >= MAX_ADDS:
                    continue
                if slot - meta["last_add"] < ADD_GAP or cost >= MAX_COST:
                    continue
                if mint.real < 8 * SOL:
                    continue
                if mint.price() / (cost / tokens) - 1.0 < 0.0:
                    continue
                if self.flow_ratio(mint, slot) < 1.0:
                    continue
                amount = min(mint.real // 100, ADD_STAKE)
                candidates.append((2, mint.real, mint_id, amount))
            elif mint_id not in self.pending_buy:
                if slot - mint.created > VEL_AGE:
                    continue
                if mint.real < threshold or len(mint.buyers) < VEL_BUYERS:
                    continue
                if mint.creator_sell > CREATOR_SELL_MAX:
                    continue
                if self.flow_ratio(mint, slot) < 1.0:
                    continue
                amount = min(mint.real // 100, STAKE)
                candidates.append((3, mint.real, mint_id, amount))
        candidates.sort(key=lambda item: (-item[0], -item[1], item[2]))
        free = self.caps["max_open_positions"] - len(self.positions) \
            - len(self.pending_buy)
        cash = self.cash
        for _pri, _real, mint_id, amount in candidates:
            if len(orders) >= self.caps["max_orders_per_batch"]:
                break
            is_new = mint_id not in self.positions
            if is_new and free <= 0:
                continue
            if amount < 10_000_000 or cash < amount + SOL // 10:
                continue
            orders.append({"side": "buy", "mint": mint_id,
                           "quote_lamports": str(int(amount)),
                           "max_slippage_bps": BUY_SLIPPAGE_BPS})
            cash -= amount
            self.mints[mint_id].entered = slot
            if is_new:
                free -= 1
                self.pending_buy.add(mint_id)
            else:
                meta = self.meta[mint_id]
                meta["adds"] += 1
                meta["last_add"] = slot
        return orders


def main():
    bot = None
    out = sys.stdout
    for line in sys.stdin:
        if not line.strip():
            continue
        msg = json.loads(line)
        kind = msg.get("type")
        if kind == "hello":
            bot = Bot(msg)
        elif kind == "batch" and bot is not None:
            bot.apply(msg)
            orders = bot.decide(msg["slot"])
            for index, order in enumerate(orders):
                order["client_id"] = "o%d" % (bot.seq * 16 + index + 1)
            bot.seq += 1
            out.write(json.dumps({"type": "reply", "seq": msg["seq"],
                                  "orders": orders},
                                 separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            return


if __name__ == "__main__":
    main()
