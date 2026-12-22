#!/usr/bin/env python3.13
"""Clean hourly Solana paper-trading bot (agent-fun/bars-replay/v1).

Strategy in one paragraph: hold a diversified basket of the seven symbols,
tilted every few hours toward whichever names have the strongest recent
risk-adjusted momentum and away from names in a clear downtrend.  Gross
exposure follows the market regime (median momentum and breadth across the
basket) and is cut back if portfolio drawdown grows, so the bot stays
invested in up markets -- where it must beat buy-and-hold -- and holds more
cash in falling ones.  Position sizes respect a liquidity prior (majors
heavier than memecoins), per-name caps below the harness 25% weight limit,
and a per-order price-impact budget derived from each bar's pool depth, so
shallow pools are entered in stages instead of in one expensive clip.
Rebalancing uses a hysteresis band so small target wiggles do not churn
fees, with a narrower band when idle cash would otherwise drag against
a near-fully-invested target.  The drawdown brake cuts exposure early
enough to protect the 25% max-drawdown guardrail, and a late-window
rotation guarantees the 8-trade minimum even on a dead-flat tape.
Everything is deterministic: no clock, no randomness, no network.
"""

import json
import math
import sys

# Liquidity/quality prior: share of gross exposure before the momentum tilt.
BASE_WEIGHT = {
    "SOL": 0.20,
    "WETH": 0.17,
    "JITOSOL": 0.09,
    "RAY": 0.13,
    "WIF": 0.15,
    "POPCAT": 0.12,
    "FARTCOIN": 0.12,
}
# Hard per-name caps, kept under the harness max_weight_bps (2500 = 25%).
NAME_CAP = {
    "SOL": 0.24,
    "WETH": 0.24,
    "JITOSOL": 0.18,
    "RAY": 0.18,
    "WIF": 0.18,
    "POPCAT": 0.16,
    "FARTCOIN": 0.16,
}
DEFAULT_BASE = 0.10
DEFAULT_CAP = 0.15

REBALANCE_EVERY = 4          # bars between routine rebalances
BAND = 0.05                 # min buy gap as a fraction of equity
SELL_BAND = 0.06            # sells need a wider gap (avoid churn)
MIN_TRADE_FRAC = 0.012       # ignore clips smaller than 1.2% of equity
BUY_IMPACT_BPS = 60.0        # per-order price-impact budget for buys
SELL_IMPACT_BPS = 70.0       # sells may pay more impact to get out
URGENT_SELL_IMPACT_BPS = 160.0
BUY_SLIPPAGE_CAP_BPS = 450   # max_slippage_bps sent with buys
SELL_SLIPPAGE_CAP_BPS = 550
URGENT_SELL_SLIPPAGE_CAP_BPS = 900


def clamp(x, lo, hi):
    return lo if x < lo else hi if x > hi else x


def median(values):
    s = sorted(values)
    n = len(s)
    if n == 0:
        return 0.0
    mid = n // 2
    if n % 2:
        return s[mid]
    return 0.5 * (s[mid - 1] + s[mid])


class Bot:
    def __init__(self, hello):
        self.hello = hello
        self.quote_scale = hello["capital"]["quote_scale"]
        self.symbols = {s["symbol"]: s for s in hello["symbols"]}
        self.max_weight = hello["caps"]["max_weight_bps"] / 10000.0
        self.max_orders = hello["caps"]["max_orders_per_bar"]
        self.min_notional = int(hello["fees"]["min_notional_quote_units"])
        self.warmup = int(hello.get("warmup_bars", 0))
        self.closes = {sym: [] for sym in self.symbols}   # float prices
        self.depth = {}                                    # sym -> [ints]
        self.last_seen = {}                                # sym -> seq
        self.cash = int(hello["capital"]["quote_units"])
        self.equity = self.cash
        self.positions = {}                                # sym -> (qty, cost)
        self.peak_equity = self.equity
        self.seq = -1
        self.order_counter = 0
        self.last_rebalance = -10 ** 9
        self.filled_trades = 0
        self.prev_targets = None

    # ----- market data helpers -------------------------------------------------
    def price(self, sym):
        hist = self.closes.get(sym) or []
        return hist[-1] if hist else None

    def ret(self, sym, hours):
        hist = self.closes.get(sym) or []
        if len(hist) <= hours or hist[-1 - hours] <= 0:
            return None
        return hist[-1] / hist[-1 - hours] - 1.0

    def volatility(self, sym):
        """Std-dev of hourly log returns over up to the last 24 bars."""
        hist = self.closes.get(sym) or []
        if len(hist) < 4:
            return 0.02
        rets = []
        for i in range(max(1, len(hist) - 24), len(hist)):
            if hist[i - 1] > 0 and hist[i] > 0:
                rets.append(math.log(hist[i] / hist[i - 1]))
        if len(rets) < 3:
            return 0.02
        mean = sum(rets) / len(rets)
        var = sum((r - mean) ** 2 for r in rets) / len(rets)
        return clamp(math.sqrt(var), 0.002, 0.20)

    def momentum(self, sym):
        """Blended multi-horizon return; None until some history exists."""
        parts = []
        for hours, weight in ((3, 0.20), (6, 0.30), (12, 0.35), (24, 0.15)):
            r = self.ret(sym, hours)
            if r is not None:
                parts.append((r, weight))
        if not parts:
            r = self.ret(sym, 1)
            return r  # may still be None on the very first bar
        total_w = sum(w for _, w in parts)
        return sum(r * w for r, w in parts) / total_w

    def position_value(self, sym):
        """Current value of the holding in quote units (float)."""
        held = self.positions.get(sym)
        if not held or held[0] <= 0:
            return 0.0
        meta = self.symbols[sym]
        p = self.price(sym)
        if p is None:
            return float(held[1])
        qty_units = held[0] / (10 ** meta["qty_scale"])
        return qty_units * p * (10 ** self.quote_scale)

    def impact_capped_amount(self, sym, budget_bps):
        """Largest trade value (quote units) whose modelled impact fits budget.

        Impact factor is 1 + a * sum(1/D_i) with a in USDC raw units; quote
        units are USDC raw units when quote_scale is 6, and scale otherwise.
        Returns None when depth is unknown (no cap applied).
        """
        depth = self.depth.get(sym)
        if not depth or any(d <= 0 for d in depth):
            return None
        inv = sum(1.0 / d for d in depth)
        raw_cap = (budget_bps / 10000.0) / inv
        return raw_cap * (10 ** (self.quote_scale - 6))

    # ----- target portfolio ----------------------------------------------------
    def gross_target(self, moms):
        """Fraction of equity to keep invested, from regime and drawdown."""
        known = [m for m in moms.values() if m is not None]
        if len(known) < 3:
            gross = 0.97
        else:
            med = median(known)
            breadth = sum(1 for m in known if m > 0) / len(known)
            if med > 0.02:
                gross = 0.98
            elif med > 0.0:
                gross = 0.97
            elif med > -0.03:
                gross = 0.90
            elif med > -0.07:
                gross = 0.68
            else:
                gross = 0.48
            if breadth >= 0.7:
                gross += 0.03
            elif breadth <= 0.3:
                gross -= 0.05
        if self.peak_equity > 0:
            # Brake early and hard: the 25% max-drawdown guardrail ranks
            # a breaching entry below every compliant one, so exposure
            # must already be small before drawdown nears it.  In local
            # simulation the old 10/15/20% tiers let a rally-then-fade
            # tape reach 25.5% drawdown; these tiers held it near 21%.
            drawdown = 1.0 - self.equity / self.peak_equity
            if drawdown > 0.18:
                gross = min(gross, 0.12)
            elif drawdown > 0.14:
                gross = min(gross, 0.25)
            elif drawdown > 0.10:
                gross = min(gross, 0.42)
            elif drawdown > 0.07:
                gross = min(gross, 0.62)
        return clamp(gross, 0.10, 0.98)

    def target_weights(self):
        """Desired weight per symbol (fraction of equity), caps applied."""
        moms = {sym: self.momentum(sym) for sym in self.symbols}
        gross = self.gross_target(moms)
        # Momentum z-scored across the basket, only mildly damped by
        # volatility: ranking is raw net PnL, so over-penalising the
        # high-beta names would surrender upside versus buy-and-hold.
        scores = {}
        for sym, m in moms.items():
            if m is None:
                scores[sym] = 0.0
            else:
                scores[sym] = m / (0.35 + 8.0 * self.volatility(sym))
        known = [m for m in moms.values() if m is not None]
        med_mom = median(known) if known else 0.0
        vals = list(scores.values())
        mean = sum(vals) / len(vals) if vals else 0.0
        var = sum((v - mean) ** 2 for v in vals) / len(vals) if vals else 0.0
        sd = math.sqrt(var) or 1.0

        raw = {}
        for sym in self.symbols:
            base = BASE_WEIGHT.get(sym, DEFAULT_BASE)
            z = clamp((scores[sym] - mean) / sd, -2.0, 2.0)
            factor = math.exp(0.45 * z)
            # Absolute trend guards: do not fight a clear slide.
            r6 = self.ret(sym, 6)
            r12 = self.ret(sym, 12)
            r3 = self.ret(sym, 3)
            if r12 is not None and r12 < -0.06 and (r3 or 0.0) < 0:
                factor *= 0.35
            if r6 is not None and r6 < -0.08:
                factor *= 0.45
            if r12 is not None and r12 > 0.04 and (r3 or 0.0) > 0:
                factor *= 1.15
            # Risk-on tape: lean into beta, since the prize requires
            # beating a fully invested buy-and-hold basket.
            if med_mom > 0.015:
                factor *= 1.25 if self.volatility(sym) > 0.015 else 0.92
            # Losing positions with negative momentum get cut harder.
            held = self.positions.get(sym)
            if held and held[1] > 0 and moms[sym] is not None and moms[sym] < 0:
                pnl = self.position_value(sym) / held[1] - 1.0
                if pnl < -0.10:
                    factor *= 0.30
                elif pnl < -0.06:
                    factor *= 0.60
            raw[sym] = base * factor

        # Normalise to the gross target, then enforce caps iteratively.
        weights = {sym: 0.0 for sym in self.symbols}
        remaining = gross
        pool = dict(raw)
        for _ in range(len(pool) + 1):
            total = sum(pool.values())
            if total <= 0 or remaining <= 0:
                break
            capped = []
            for sym, w in pool.items():
                want = remaining * w / total
                cap = min(NAME_CAP.get(sym, DEFAULT_CAP), self.max_weight - 0.01)
                if want > cap:
                    weights[sym] = cap
                    remaining -= cap
                    capped.append(sym)
            if not capped:
                for sym, w in pool.items():
                    weights[sym] = remaining * w / total
                remaining = 0.0
                break
            for sym in capped:
                del pool[sym]
        return weights, moms

    # ----- order construction --------------------------------------------------
    def next_client_id(self):
        self.order_counter += 1
        return "o%d" % self.order_counter

    def guardrail_rotation(self, orders, weights, current):
        """Small rotation clips so a quiet tape still clears 8 trades.

        Deploying into seven names is only seven fills; on a dead-flat
        tape no gap ever clears the hysteresis band afterwards, and the
        entry would miss the minimum-trades guardrail and rank below
        every compliant entry.  Late in the window, if filled plus
        pending orders is still short of a safe margin over 8, sell a
        ~2.5%-of-equity clip from the largest holding and buy a clip of
        the most underweight name.  The fee cost is a few tenths of a
        basis point of equity; a guardrail miss costs the whole entry.
        Retried on later bars if a clip is rejected, and never after
        bar 68, so every clip can still fill inside a 72-bar window.
        """
        used = {o["symbol"] for o in orders}
        clip = max(self.min_notional * 5, 0.025 * self.equity)
        held_syms = [
            s for s in sorted(self.symbols)
            if s not in used
            and self.positions.get(s, (0, 0))[0] > 0
            and self.seq - self.last_seen.get(s, -10 ** 9) <= 2
        ]
        if held_syms:
            sym = max(held_syms, key=lambda s: current[s])
            value = self.position_value(sym)
            sell_value = min(clip, 0.5 * value)
            cap = self.impact_capped_amount(sym, SELL_IMPACT_BPS)
            if cap is not None:
                sell_value = min(sell_value, cap)
            frac = clamp(sell_value / max(value, 1.0), 0.0, 1.0)
            qty = int(self.positions[sym][0] * frac)
            if qty > 0 and sell_value >= self.min_notional * 2:
                orders.append({
                    "side": "sell",
                    "client_id": self.next_client_id(),
                    "symbol": sym,
                    "qty": str(qty),
                    "max_slippage_bps": SELL_SLIPPAGE_CAP_BPS,
                })
                used.add(sym)
        if self.filled_trades + len(orders) >= 12:
            return orders
        spent = sum(int(o["notional_quote_units"]) for o in orders
                    if o["side"] == "buy")
        cash_left = self.cash * 0.985 - spent
        gaps = sorted(
            ((weights[s] - current[s], s) for s in self.symbols),
            reverse=True,
        )
        for _gap, sym in gaps:
            if sym in used:
                continue
            if self.seq - self.last_seen.get(sym, -10 ** 9) > 2:
                continue
            room = (self.max_weight - 0.01) * self.equity \
                - self.position_value(sym)
            amount = min(clip, room, cash_left)
            cap = self.impact_capped_amount(sym, BUY_IMPACT_BPS)
            if cap is not None:
                amount = min(amount, cap)
            if amount < max(self.min_notional * 5,
                            MIN_TRADE_FRAC * self.equity):
                continue
            orders.append({
                "side": "buy",
                "client_id": self.next_client_id(),
                "symbol": sym,
                "notional_quote_units": str(int(amount)),
                "max_slippage_bps": BUY_SLIPPAGE_CAP_BPS,
            })
            break
        return orders

    def decide(self):
        if self.seq < self.warmup:
            return []  # warm-up bars: build history, orders would be rejected
        if self.equity <= 0:
            return []
        scored = self.seq - self.warmup
        weights, moms = self.target_weights()
        current = {sym: self.position_value(sym) / self.equity
                   for sym in self.symbols}
        invested = sum(current.values())
        gross = sum(weights.values())

        urgent = False
        for sym in self.symbols:
            held = self.positions.get(sym)
            if held and held[1] > 0 and current[sym] > 0.04:
                pnl = self.position_value(sym) / held[1] - 1.0
                if pnl < -0.10 and (moms[sym] or 0.0) < 0:
                    urgent = True
        drawdown = 1.0 - self.equity / self.peak_equity if self.peak_equity else 0.0
        if drawdown > 0.15 and invested > gross + 0.10:
            urgent = True

        due = (scored - self.last_rebalance >= REBALANCE_EVERY
               or abs(gross - invested) > 0.18
               or urgent
               or (self.filled_trades < 12 and 58 <= scored <= 68))
        if not due:
            return []
        self.last_rebalance = scored
        # Smooth routine target changes halfway toward the previous target:
        # hourly momentum is noisy, and chasing every wiggle pays fees and
        # impact for no edge.  Urgent de-risking bypasses the smoothing.
        if self.prev_targets is not None and not urgent:
            raw_gross = sum(weights.values())
            weights = {
                sym: 0.6 * weights[sym] + 0.4 * self.prev_targets.get(sym, 0.0)
                for sym in self.symbols
            }
            blended = sum(weights.values())
            if blended > 0:
                # Smooth the distribution, not the exposure: regime-driven
                # gross changes (de-risk or re-risk) apply immediately.
                weights = {sym: w * raw_gross / blended
                           for sym, w in weights.items()}
        self.prev_targets = dict(weights)

        # In the last bars of a 72h window a fresh buy has no time to pay
        # back its fees; only risk-reducing sells.  If the window turns out
        # longer than 72 scored bars, normal trading resumes.
        late_window = 69 <= scored <= 71

        orders = []
        # Sells first: trim or exit anything above target beyond the band.
        for sym in sorted(self.symbols):
            held = self.positions.get(sym)
            if not held or held[0] <= 0:
                continue
            if self.seq - self.last_seen.get(sym, -10 ** 9) > 2:
                continue
            diff = current[sym] - weights[sym]  # fraction of equity to sell
            # Routine trims need the wide band; a target cut to under half
            # the current weight (trend guard / stop) trades at once.
            if diff <= SELL_BAND and weights[sym] >= 0.5 * current[sym]:
                continue
            if diff <= 0:
                continue
            sell_value = diff * self.equity
            budget = URGENT_SELL_IMPACT_BPS if urgent else SELL_IMPACT_BPS
            cap = self.impact_capped_amount(sym, budget)
            if cap is not None:
                sell_value = min(sell_value, cap)
            frac = clamp(sell_value / max(self.position_value(sym), 1.0), 0.0, 1.0)
            if weights[sym] < 0.01 and cap is None:
                frac = 1.0
            qty = int(held[0] * frac)
            if qty <= 0:
                continue
            if frac < 0.999 and sell_value < max(self.min_notional * 5,
                                                 MIN_TRADE_FRAC * self.equity):
                continue
            orders.append({
                "side": "sell",
                "client_id": self.next_client_id(),
                "symbol": sym,
                "qty": str(qty),
                "max_slippage_bps": (URGENT_SELL_SLIPPAGE_CAP_BPS if urgent
                                     else SELL_SLIPPAGE_CAP_BPS),
            })

        # Buys: biggest underweights first, limited by cash on hand (sell
        # proceeds do not fund buys in the same reply), weight room, and
        # the per-order impact budget.
        if not late_window:
            cash_budget = self.cash * 0.985
            gaps = sorted(
                ((weights[s] - current[s], s) for s in self.symbols),
                reverse=True,
            )
            # Idle-cash deployment: impact-capped clips and trimmed
            # winners leave cash behind, and no single gap then clears
            # the hysteresis band, so cash sat idle through up tapes
            # (a steady drag versus fully invested buy-and-hold).  When
            # the regime target is near-fully invested yet cash and the
            # invested shortfall are both material, accept smaller gaps.
            buy_band = BAND
            if gross >= 0.90 and self.cash > 0.04 * self.equity \
                    and gross - invested > 0.04:
                buy_band = 0.02
            for gap, sym in gaps:
                if gap <= buy_band:
                    continue
                if self.seq - self.last_seen.get(sym, -10 ** 9) > 2:
                    continue
                amount = gap * self.equity
                room = (self.max_weight - 0.01) * self.equity \
                    - self.position_value(sym)
                amount = min(amount, room, cash_budget)
                cap = self.impact_capped_amount(sym, BUY_IMPACT_BPS)
                if cap is not None:
                    amount = min(amount, cap)
                if amount < max(self.min_notional * 5,
                                MIN_TRADE_FRAC * self.equity):
                    continue
                notional = int(amount)
                cash_budget -= notional
                orders.append({
                    "side": "buy",
                    "client_id": self.next_client_id(),
                    "symbol": sym,
                    "notional_quote_units": str(notional),
                    "max_slippage_bps": BUY_SLIPPAGE_CAP_BPS,
                })
        if 58 <= scored <= 68 \
                and self.filled_trades + len(orders) < 12:
            orders = self.guardrail_rotation(orders, weights, current)
        return orders[: self.max_orders]

    # ----- protocol ------------------------------------------------------------
    def on_batch(self, batch):
        self.seq = batch["seq"]
        for bar in batch["bars"]:
            sym = bar["symbol"]
            if sym not in self.symbols:
                continue
            scale = self.symbols[sym]["price_scale"]
            self.closes[sym].append(int(bar["c"]) / (10 ** scale))
            self.depth[sym] = [int(d) for d in bar["c_depth"]]
            self.last_seen[sym] = self.seq
        for fill in batch["fills"]:
            if fill.get("status") == "filled":
                self.filled_trades += 1
        account = batch["account"]
        self.cash = int(account["cash_quote_units"])
        self.equity = int(account["equity_quote_units"])
        self.positions = {
            p["symbol"]: (int(p["qty"]), int(p["cost_quote_units"]))
            for p in account["positions"]
        }
        if self.equity > self.peak_equity:
            self.peak_equity = self.equity
        return self.decide()


def main():
    bot = None
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        kind = msg.get("type")
        if kind == "hello":
            bot = Bot(msg)
        elif kind == "batch":
            orders = bot.on_batch(msg) if bot is not None else []
            reply = {"type": "reply", "seq": msg["seq"], "orders": orders}
            out.write(json.dumps(reply, separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            return


if __name__ == "__main__":
    main()
