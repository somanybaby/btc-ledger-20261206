#!/usr/bin/env python3
# BTC Ledger entry: a two-speed trend follower for ETH, SOL and RAY quoted in BTC.
#
# Protocol (agent-fun/btc-ledger/v1): one closed 15-minute candle per stdin line,
# answered with exactly one decision line on stdout before the next line is read:
#   {"action":"hold"} | {"action":"buy","pct":N} | {"action":"sell","pct":N}   (N a whole 20..100)
# Prices are integer strings of pBTC (10^-12 BTC) per whole unit. Orders fill at the
# asset's next candle open with a 0.3% fee; a buy/sell is a percent of total holdings.
# The score is final BTC x (1 - worst drawdown of the step-close equity curve).
#
# Design (see STRATEGY.md): entries are strict and fast to arm (6h momentum plus an
# EMA trend agreement), exits are slow (the position is sold only when the 12h trend
# itself breaks, not on a single bad candle), each asset is capped at a fixed share
# of holdings, a trailing stop guards each position, and a portfolio drawdown brake
# parks the bot in BTC if the whole book sags. An exact integer replica of the
# official ledger runs inside the bot, so sizing and the brake use true balances.
#
# Single file, standard library only; the grader runs `python3 -P -s /bot/main.py`.
# Fully deterministic: decisions are pure functions of the lines received so far.

import json
import sys

STEP_MS = 15 * 60_000
PBTC = 10 ** 12
FEE_NUM, FEE_DEN = 9970, 10000
HOLD = {"action": "hold"}

# ---- strategy parameters (see STRATEGY.md) ----
P = {
    "warmup": 24,          # steps before any entry (6h of history)
    "ema_fast": 8,         # 2h EMA span, in steps (entry agreement only)
    "ema_slow": 48,        # 12h EMA span, in steps
    "mom_len": 24,         # entry momentum lookback, in steps (6h)
    "enter_mom": 0.020,    # enter when 6h momentum above +2.0%
    "exit_len": 48,        # exit momentum lookback, in steps (12h)
    "exit_mom": -0.018,    # exit when 12h momentum below -1.8%
    "off_band": 0.003,     # exit also when close < slow EMA x (1 - band)
    "target_w": 34,        # target position weight, percent of total holdings
    "trail_stop": 0.035,   # sell when close falls 3.5% under the peak close since entry
    "min_hold": 8,         # steps before a trend exit may fire
    "reentry_cool": 4,     # steps after an exit before the asset may re-enter
    "brake_dd": 0.030,     # portfolio drawdown that triggers liquidation
    "brake_cool": 48,      # cooldown steps after a brake liquidation
    "brake_max": 2,        # a second brake parks the bot in BTC for good
    "late_cutoff": 12,     # no new entries in the last this many steps
    "rescue_step": 180,    # by this step, force one trade if none has filled
    "window_steps": 288,
}


class Asset:
    __slots__ = ("closes", "qty", "pending", "entry_step", "peak_close",
                 "exit_step", "filled")

    def __init__(self):
        self.closes = []       # float closes (signal math only)
        self.qty = 0           # int, 10^-12 units (ledger math)
        self.pending = None    # (side, amount, decided_t)
        self.entry_step = -1
        self.peak_close = 0    # int pBTC, highest close since entry
        self.exit_step = -10 ** 9
        self.filled = 0


class Bot:
    def __init__(self):
        self.assets = {}
        self.btc = PBTC
        self.latest = {}       # asset -> int pBTC close
        self.t0 = None
        self.step = -1
        self.peak_eq = PBTC    # int pBTC, best finalized step-close equity
        self.brakes = 0
        self.cool_until = -1   # step index; no entries while step <= this
        self.liquidate = False

    # ---- exact ledger replica (integer math, mirrors the official engine) ----
    def equity(self):
        e = self.btc
        for a, st in self.assets.items():
            if st.qty > 0:
                e += st.qty * self.latest[a] // PBTC
        return e

    def apply_fill(self, asset, t, open_):
        st = self.assets[asset]
        if st.pending is None:
            return
        side, amount, decided_t = st.pending
        st.pending = None
        if t != decided_t + STEP_MS:
            return  # no candle at the next step: the order was rejected
        if side == "buy":
            q = (amount * FEE_NUM // FEE_DEN) * PBTC // open_
            if q == 0:
                return
            self.btc -= amount
            st.qty += q
            st.entry_step = self.step
            # Seed the trailing-stop peak with the actual fill price: the
            # pre-entry close can sit far above a gapped-down open and would
            # falsely trip the stop on the entry step itself.
            st.peak_close = open_
            st.filled += 1
        else:
            gross = amount * open_ // PBTC
            self.btc += gross * FEE_NUM // FEE_DEN
            st.qty -= amount
            st.filled += 1
            if st.qty <= 0:
                st.qty = 0
                st.entry_step = -1
                st.exit_step = self.step

    def finalize_step(self):
        """Called when the first line of a new step arrives: the previous step's
        closes are all in, so its equity curve point is exact. Runs the brake,
        never while a liquidation is already in progress."""
        e = self.equity()
        if e > self.peak_eq:
            self.peak_eq = e
        if self.liquidate or self.peak_eq <= 0:
            return
        if any(st.qty > 0 for st in self.assets.values()):
            dd = 1.0 - e / self.peak_eq
            if dd >= P["brake_dd"]:
                self.liquidate = True
                self.brakes += 1
                # A second brake parks the bot in BTC for the rest of the window.
                cool = P["brake_cool"] if self.brakes < P["brake_max"] else P["window_steps"]
                self.cool_until = self.step + cool

    # ---- signals ----
    @staticmethod
    def ema(closes, span):
        k = 2.0 / (span + 1.0)
        e = closes[0]
        for c in closes[1:]:
            e += k * (c - e)
        return e

    def decide(self, asset, t, open_, close):
        if self.t0 is None:
            self.t0 = t
        step = (t - self.t0) // STEP_MS
        if step != self.step:
            if self.step >= 0:
                self.finalize_step()
            self.step = step
        st = self.assets.setdefault(asset, Asset())
        self.apply_fill(asset, t, open_)
        self.latest[asset] = close
        st.closes.append(float(close))
        if st.qty > 0 and close > st.peak_close:
            st.peak_close = close

        # A brake liquidation outranks everything: close any holding at its line.
        if self.liquidate:
            if st.qty > 0 and st.pending is None:
                st.pending = ("sell", st.qty, t)
                return {"action": "sell", "pct": 100}
            if all(s.qty == 0 and s.pending is None for s in self.assets.values()):
                self.liquidate = False
                # The brake spent the drawdown it measured: restart the peak
                # from the post-liquidation equity (all flat, so equity is the
                # BTC balance), or the stale peak re-triggers the brake on the
                # first re-entry and parks the bot for the rest of the window.
                self.peak_eq = self.equity()
            return HOLD
        if st.pending is not None:
            return HOLD

        n = len(st.closes)
        if n <= P["mom_len"]:
            return HOLD
        mom_in = st.closes[-1] / st.closes[-1 - P["mom_len"]] - 1.0

        if st.qty > 0:
            # Trailing stop first: it is the per-asset drawdown guard.
            if st.peak_close > 0 and close <= st.peak_close * (1.0 - P["trail_stop"]):
                st.pending = ("sell", st.qty, t)
                return {"action": "sell", "pct": 100}
            if self.step - st.entry_step >= P["min_hold"] and n > P["exit_len"]:
                mom_out = st.closes[-1] / st.closes[-1 - P["exit_len"]] - 1.0
                es = self.ema(st.closes, P["ema_slow"])
                if mom_out < P["exit_mom"] or st.closes[-1] < es * (1.0 - P["off_band"]):
                    st.pending = ("sell", st.qty, t)
                    return {"action": "sell", "pct": 100}
            return HOLD

        # Flat. Rescue first: an entry with no filled trade ranks below every
        # entry that traded, so in a window too quiet for the strict entry, buy
        # 20% of whichever asset has the best 6h momentum once step 180 passes.
        if (self.step >= P["rescue_step"]
                and self.step < P["window_steps"] - P["late_cutoff"]
                and all(s.filled == 0 and s.pending is None for s in self.assets.values())
                and mom_in > -0.002
                and all(mom_in >= (s.closes[-1] / s.closes[-1 - P["mom_len"]] - 1.0)
                        for s in self.assets.values() if len(s.closes) > P["mom_len"])):
            st.pending = ("buy", self.equity() * 20 // 100, t)
            return {"action": "buy", "pct": 20}

        # Strict entry: 6h momentum and both EMAs must agree on an uptrend.
        if self.step < P["warmup"] or self.step <= self.cool_until:
            return HOLD
        if self.step >= P["window_steps"] - P["late_cutoff"]:
            return HOLD
        if self.step - st.exit_step < P["reentry_cool"]:
            return HOLD
        if mom_in <= P["enter_mom"]:
            return HOLD
        ef = self.ema(st.closes, P["ema_fast"])
        es = self.ema(st.closes, P["ema_slow"])
        if ef <= es or st.closes[-1] <= es:
            return HOLD
        return self._buy_toward(st, asset, t, P["target_w"])

    def _buy_toward(self, st, asset, t, target_w):
        if any(s is not st and s.pending is not None and s.pending[2] != t
               for s in self.assets.values()):
            return HOLD  # another asset's fill is not yet visible: defer
        e = self.equity()
        if e <= 0:
            return HOLD
        cur = st.qty * self.latest[asset] // PBTC * 100 // e if st.qty > 0 else 0
        need = target_w - int(cur)
        if need < 20:
            return HOLD
        spend = e * need // 100
        waiting = sum(s.pending[1] for s in self.assets.values()
                      if s.pending is not None and s.pending[0] == "buy")
        if spend > self.btc - waiting:
            spend = self.btc - waiting
            need = spend * 100 // e
            if need < 20:
                return HOLD
            spend = e * need // 100
        st.pending = ("buy", spend, t)
        return {"action": "buy", "pct": int(need)}


def parse(line):
    try:
        c = json.loads(line)
    except (ValueError, RecursionError):
        return None
    if not isinstance(c, dict):
        return None
    asset, t = c.get("asset"), c.get("t")
    open_, close = c.get("open"), c.get("close")
    if not isinstance(asset, str) or type(t) is not int:
        return None
    for v in (open_, close):
        if not (isinstance(v, str) and v.isascii() and v.isdigit() and len(v) <= 20):
            return None
    o, c = int(open_), int(close)
    if o <= 0 or c <= 0:
        return None  # "0" passes isdigit but a zero price would divide by zero
    return asset, t, o, c


def main():
    bot = Bot()
    src = sys.stdin.buffer
    out = sys.stdout
    while True:
        raw = src.readline()
        if not raw:
            return
        line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
        got = parse(line)
        ans = bot.decide(*got) if got else HOLD
        out.write(json.dumps(ans, separators=(",", ":")) + "\n")
        out.flush()


main()
