"""Drift-rider bot for make.fun btc-race-24h-20261201-1800.

Trades Coinbase Wrapped BTC (cbBTC) minute by minute on 1-minute on-chain
bars, long only, with $1,000 of paper money. Standard library only, fully
deterministic: every decision is integer arithmetic on the closes seen so
far, no clock, no randomness, no network, no files.

Two lots share the single long-only position:

* CORE lot -- rides the slow drift. It buys 70% of cash when the 120-bar
  (2-hour) return is above +20 bps, and sells when the 120-bar return falls
  below -50 bps or the 30-bar return falls below -150 bps. In a steady
  uptrend it stays invested; in a slide it steps aside and waits in cash.
* DIP lot -- buys $250 of a short dip while the slow trend is still up:
  the 120-bar return is positive and the 15-bar return has dropped below
  -25 bps. It sells when the 15-bar return recovers above +40 bps, after
  60 bars, or if the lot itself is down 50 bps. Only one dip lot is open
  at a time, so dips are sampled, not chased.

No new buys are placed once 1380 bars have been seen, so the bot is never
caught entering just before the window ends and the final flatten.

Orders decided on the batch of bar k fill at the open of bar k+1, so every
decision uses closes up to bar k only. Lots are tracked from the fills the
harness reports (each fill carries the client_id of the order that made
it), never from estimates, so a rejected order never opens a phantom lot.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

SYMBOL = "CBBTC"

# --- strategy parameters (basis points, bars, micro-USDC) ---
CORE_ENTER_N = 120       # slow-trend lookback for the core entry
CORE_ENTER_BPS = 20      # 120-bar return above this -> buy the core lot
CORE_EXIT_N = 120        # slow-trend lookback for the core exit
CORE_EXIT_BPS = -50      # 120-bar return below this -> sell the core lot
CORE_FAST_N = 30         # fast lookback for the core exit
CORE_FAST_BPS = -150     # 30-bar return below this -> sell the core lot
CORE_SIZE_BPS = 7000     # core lot buys 70% of cash

DIP_N = 15               # dip lookback
DIP_ENTER_BPS = -25      # 15-bar return below this -> buy a dip lot
DIP_EXIT_BPS = 40        # 15-bar return above this -> sell the dip lot
DIP_NOTIONAL = 250_000_000   # $250 per dip lot, in micro-USDC
DIP_MAX_HOLD = 60        # bars after which a dip lot is sold regardless
DIP_STOP_BPS = -50       # dip lot sold if it falls this far below its fill

MIN_BUY = 100_000_000    # $100: every buy must be at least this big
MAX_SLIPPAGE_BPS = 100   # fills move only ~15 bps from the close normally
LAST_NO_TRADE_BARS = 1380  # stop opening new lots after this many bars


class Lot:
    """One open lot: the filled quantity, its fill price, the bar index it
    was decided on, which kind it is ('core' or 'dip'), and the client id
    of the buy order that opened it (so a sell can name it exactly)."""

    __slots__ = ("qty", "entry", "born", "kind", "cid")

    def __init__(self, qty, entry, born, kind, cid):
        self.qty = qty
        self.entry = entry
        self.born = born
        self.kind = kind
        self.cid = cid


class Bot:
    def __init__(self):
        self.closes = []        # closes of CBBTC bars seen, in order (ints)
        self.last_bar_t = None  # t of the last bar appended (skip repeats)
        self.lots = []          # open lots, oldest first
        self.pending = {}       # buy client id -> (kind, bar index decided)
        self.counter = 0        # for unique client ids

    def ret_bps(self, n):
        """Return over the last n bars in bps, or None if not enough bars."""
        closes = self.closes
        if len(closes) <= n:
            return None
        now = closes[-1]
        then = closes[-1 - n]
        if then <= 0:
            return None
        return now * 10000 // then - 10000

    def _next_id(self, kind):
        self.counter += 1
        return "%s-%d" % (kind, self.counter)

    def on_batch(self, state, batch):
        # Fold in the fills of the orders decided on the previous batch.
        # A filled buy opens a lot at its real filled quantity and price;
        # a filled sell closes the lot its client id names; a rejected
        # order changes nothing, so a rejected buy never opens a lot and
        # a rejected sell leaves its lot open to be retried next bar.
        for fill in batch.get("fills", []):
            if fill.get("status") != "filled":
                continue
            cid = fill.get("client_id", "")
            if fill.get("side") == "buy" and cid in self.pending:
                kind, born = self.pending.pop(cid)
                self.lots.append(Lot(
                    qty=int(fill["qty"]),
                    entry=int(fill["price"]),
                    born=born,
                    kind=kind,
                    cid=cid,
                ))
            elif fill.get("side") == "sell" and cid.startswith("sell-"):
                target = cid[5:]
                self.lots = [lot for lot in self.lots if lot.cid != target]

        # Record this batch's close, once per bar.
        for bar in batch.get("bars", []):
            if bar.get("symbol") == SYMBOL and bar.get("t") != self.last_bar_t:
                self.last_bar_t = bar.get("t")
                self.closes.append(int(bar["c"]))

        if state.warming_up:
            return []
        if len(self.closes) <= CORE_ENTER_N:
            return []

        orders = []
        close = self.closes[-1]
        bar_idx = len(self.closes) - 1
        ret120 = self.ret_bps(CORE_ENTER_N)
        ret30 = self.ret_bps(CORE_FAST_N)
        ret15 = self.ret_bps(DIP_N)
        core_lot = next((lot for lot in self.lots if lot.kind == "core"), None)
        dip_lot = next((lot for lot in self.lots if lot.kind == "dip"), None)

        # --- exits first: free the slot before any new entry ---
        if core_lot is not None and ret120 is not None and ret30 is not None:
            if ret120 < CORE_EXIT_BPS or ret30 < CORE_FAST_BPS:
                orders.append({
                    "side": "sell", "symbol": SYMBOL,
                    "qty": core_lot.qty,
                    "max_slippage_bps": MAX_SLIPPAGE_BPS,
                    "client_id": "sell-" + core_lot.cid,
                })
                core_lot = None

        if dip_lot is not None and ret15 is not None:
            lot_ret = close * 10000 // dip_lot.entry - 10000
            age = bar_idx - dip_lot.born
            if ret15 > DIP_EXIT_BPS or age >= DIP_MAX_HOLD or lot_ret <= DIP_STOP_BPS:
                orders.append({
                    "side": "sell", "symbol": SYMBOL,
                    "qty": dip_lot.qty,
                    "max_slippage_bps": MAX_SLIPPAGE_BPS,
                    "client_id": "sell-" + dip_lot.cid,
                })
                dip_lot = None

        # --- entries: only while the window still has room to run ---
        if len(self.closes) <= LAST_NO_TRADE_BARS:
            if core_lot is None and ret120 is not None and ret120 > CORE_ENTER_BPS:
                spend = state.cash * CORE_SIZE_BPS // 10000
                if spend >= MIN_BUY:
                    cid = self._next_id("core")
                    self.pending[cid] = ("core", bar_idx)
                    orders.append({
                        "side": "buy", "symbol": SYMBOL,
                        "notional_quote_units": spend,
                        "max_slippage_bps": MAX_SLIPPAGE_BPS,
                        "client_id": cid,
                    })
            if dip_lot is None and ret120 is not None and ret120 > 0 \
                    and ret15 is not None and ret15 < DIP_ENTER_BPS \
                    and state.cash >= DIP_NOTIONAL:
                cid = self._next_id("dip")
                self.pending[cid] = ("dip", bar_idx)
                orders.append({
                    "side": "buy", "symbol": SYMBOL,
                    "notional_quote_units": DIP_NOTIONAL,
                    "max_slippage_bps": MAX_SLIPPAGE_BPS,
                    "client_id": cid,
                })

        return orders


BOT = Bot()


def on_batch(state, batch):
    return BOT.on_batch(state, batch)


makefun_bars.run(on_batch)
