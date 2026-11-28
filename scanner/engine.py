"""Main loop for the 15-minute UP/DOWN bot.

Every cycle, for each market (BTC, Gold, Silver, Oil, Nat Gas):
  1. Read the current 15-minute window: target price, time left, Kalshi prices.
  2. Measure momentum over the last 5 minutes -> predict UP or DOWN.
  3. Price the odds of that direction winning (momentum-adjusted).
  4. Only between 7:30 and 2:00 left: if momentum is strong, still pushing, and the odds
     beat Kalshi's price after fees -> TRADE (paper always; live only if gates passed).
  5. Max one trade per asset per window. Settle results, update gates, publish to dashboard.
"""
import dataclasses
import statistics
import math
import os
import time
import traceback
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from . import db, gates, prices, schwab, variants
from .alerts import Alerter
from .config import ACCURACY_ASSETS, ASSET_LABEL, ASSET_ORDER, ASSETS, EDITABLE, SEED_SETTINGS, Config
from .kalshi import KalshiPublic, KalshiTrader, parse_time, quote
from .model import edges, fair_yes, momentum, taker_fee, up_side
from .prices import get_price

ASSETS_BY_SERIES = {}
TZ = ZoneInfo(os.getenv("TZ_NAME", "America/Chicago"))


def strike_text(m):
    st, lo, hi = m.get("strike_type"), m.get("floor_strike"), m.get("cap_strike")
    if st in ("greater", "greater_or_equal"):
        return f"≥ {lo:,}" if lo is not None else "?"
    if st in ("less", "less_or_equal"):
        return f"< {hi:,}" if hi is not None else "?"
    if st == "between":
        return f"{lo:,} – {hi:,}"
    return st or "?"


def src_label(px):
    """Short description of where the price came from, saved with every trade."""
    if not px:
        return None
    out = px.get("source") or "feed"
    if px.get("sources"):
        out += f" {px['sources']}/{px.get('max_sources', px['sources'])} ex"
    if px.get("offset"):
        out += f", gap {px['offset']:+.2f}"
    return out


def day_start_ts():
    now = datetime.now(TZ)
    return now.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()


def mmss(minutes):
    s = max(0, int(round(minutes * 60)))
    return f"{s // 60}:{s % 60:02d}"


class Engine:
    def __init__(self, cfg: Config, public=None, trader=None, price_fn=None, conn=None, btc=None, seed=True):
        self.cfg = cfg
        self.base_cfg = cfg
        self._comp_override = {"BTC": btc} if btc else {}   # tests pass fake samplers
        self.rules = {}                        # series -> Kalshi settlement rules text
        self._checked_open = set()
        self.pub = public or KalshiPublic(cfg)
        self.trader = trader
        self._injected = trader is not None      # tests pass a fake trader
        self._key_version = None
        self.demo = cfg.demo
        self._last_mode = None
        self.price_fn = price_fn or get_price
        self.c = conn or db.connect(cfg.db_path)
        if seed:
            self.seed_settings()
        self.apply_settings()
        if not db.get(self.c, "maker_since"):
            db.put(self.c, "maker_since", time.time())
        if not db.get(self.c, "exit_since"):
            db.put(self.c, "exit_since", time.time())
        if db.get(self.c, "variant_set") != variants.VARIANT_SET:      # new test line-up -> fresh counts
            db.put(self.c, "variant_set", variants.VARIANT_SET)
            db.put(self.c, "variant_since", time.time())
        self.alerts = Alerter(cfg)
        self.series = {}
        self.last_discover = 0
        self.gate_status = {}
        self.errors = []

    # ---------------- helpers ----------------
    def err(self, msg):
        print(f"[engine] {msg}")
        self.errors = (self.errors + [f"{datetime.now(TZ):%H:%M:%S} {msg}"])[-10:]

    def killed(self):
        return bool(db.get(self.c, "kill", False))

    def kill(self, reason):
        if not self.killed():
            db.put(self.c, "kill", True)
            db.put(self.c, "kill_reason", reason)
            self.alerts.send(f"KILL SWITCH ON: {reason}. Live trading stopped.", force=True)

    # ---------------- risk ----------------
    def live_risk_ok(self, cost):
        start = day_start_ts()
        rows = self.c.execute("SELECT * FROM trades WHERE mode='live' AND ts>=?", (start,)).fetchall()
        realized = sum(r["pnl"] or 0 for r in rows if r["status"] in ("won", "lost"))
        open_rows = self.c.execute("SELECT * FROM trades WHERE mode='live' AND status='open'").fetchall()
        open_cost = sum(r["price"] * r["contracts"] + r["fee"] for r in open_rows)
        if realized <= -self.cfg.max_daily_loss:
            self.kill(f"daily loss limit ${self.cfg.max_daily_loss:g} hit")
            return False, "daily loss limit"
        if len(rows) >= self.cfg.max_trades_per_day:
            return False, "max trades today"
        if len(open_rows) >= self.cfg.max_open_positions:
            return False, "max open positions"
        if realized - open_cost - cost < -self.cfg.max_daily_loss:
            return False, "would exceed daily loss budget"
        return True, ""

    def check_loss_streak(self):
        n = self.cfg.live_loss_streak_kill
        last = self.c.execute("SELECT status FROM trades WHERE mode='live' AND status IN ('won','lost') "
                              "ORDER BY settled_ts DESC LIMIT ?", (n,)).fetchall()
        if len(last) == n and all(r["status"] == "lost" for r in last):
            self.kill(f"{n} live losses in a row")

    # ---------------- settings from the dashboard ----------------
    def seed_settings(self):
        """Apply one-time rule changes shipped with updates (each only once per server)."""
        done = set(db.get(self.c, "settings_seeds") or [])
        if db.get(self.c, "settings_seed"):                  # older servers stored just one id
            done.add(db.get(self.c, "settings_seed"))
        for seed in SEED_SETTINGS:
            if seed["id"] in done:
                continue
            cur = db.get(self.c, "settings") or {}
            cur.update(seed.get("values", {}))
            db.put(self.c, "settings", cur)
            if "main_strategy" in seed:
                db.put(self.c, "main_strategy", seed["main_strategy"])
            if "paused" in seed:
                db.put(self.c, "paused_assets", sorted(set(db.get(self.c, "paused_assets") or []) | set(seed["paused"])))
            done.add(seed["id"])
            db.put(self.c, "settings_seeds", sorted(done))
            db.put(self.c, "rules_changed_at", time.time())
            db.put(self.c, "rules_changed_what", seed.get("what", "settings changed"))

    def rule_test(self, hours=24):
        """Before/after scorecard for the last rule change: 24h before it vs everything since."""
        t0 = db.get(self.c, "rules_changed_at")
        if not t0:
            return None

        def summary(rows):
            done = [r for r in rows if r["status"] in ("won", "lost")]
            wins = sum(1 for r in done if r["status"] == "won")
            return {"trades": len(done), "wins": wins,
                    "win_rate": round(100 * wins / len(done), 1) if done else None,
                    "pnl": round(sum(r["pnl"] for r in done), 2),
                    "open": sum(1 for r in rows if r["status"] == "open")}
        q = "SELECT * FROM trades WHERE mode='paper' AND ts>=? AND ts<?"
        before = [dict(r) for r in self.c.execute(q, (t0 - hours * 3600, t0))]
        after = [dict(r) for r in self.c.execute(q, (t0, time.time() + 1))]
        return {"what": db.get(self.c, "rules_changed_what") or "", "since": t0, "hours": hours,
                "elapsed_h": round((time.time() - t0) / 3600, 1),
                "before": summary(before), "after": summary(after)}

    def _variant_state(self):
        rows = [r for r in db.shadow_all(self.c) if r["ts"] >= (db.get(self.c, "variant_since") or 0)]
        return {"variants": variants.stats(rows), "variants_by_asset": variants.stats_by_asset(rows),
                "variant_since": db.get(self.c, "variant_since")}

    def main_strategy(self):
        """Which rule set the bot's own (paper / live) trades follow: 'A' = original momentum rules,
        or a strategy-test id such as 'L'. Set on the dashboard."""
        sid = db.get(self.c, "main_strategy") or "A"
        return sid if sid == "A" or variants.by_id(sid) else "A"

    def main_decision(self, m, info, q, px, mom, mins, mins_eff, usd, close_ts):
        """Trade decision for the main bot when it follows a strategy test's rules."""
        v = variants.by_id(self.main_strategy())
        p = variants.params(self.cfg, v)
        if p.get("cooldown"):
            prev = self.c.execute("SELECT status FROM trades WHERE mode='paper' AND asset=? AND close_ts=?",
                                  (info["asset"], close_ts - 900)).fetchone()
            p["_lost_last"] = bool(prev and prev["status"] == "lost")
        return v, p, variants.decide(p, m, q, px, mom, mins, mins_eff, usd, info.get("fee_multiplier", 1.0))

    def paused(self):
        """Markets the main strategy skips (set on the dashboard). Strategy tests keep running."""
        return set(db.get(self.c, "paused_assets") or [])

    def trading_hours_open(self, now=None):
        """Main strategy only trades inside the hours set on the dashboard (Central time)."""
        a, b = self.cfg.trade_start_hour, self.cfg.trade_end_hour
        if a <= 0 and b >= 24:
            return True
        now = now or datetime.now(TZ)
        h = now.hour + now.minute / 60
        return a <= h < b if a < b else (h >= a or h < b)      # also allows overnight ranges like 20 -> 8

    def hours_text(self):
        f = lambda x: datetime(2000, 1, 1, int(x) % 24, int(round((x % 1) * 60))).strftime("%-I:%M %p").replace(":00", "")
        return f"{f(self.cfg.trade_start_hour)}–{f(self.cfg.trade_end_hour)}"

    def apply_settings(self):
        over = {k: float(v) for k, v in (db.get(self.c, "settings") or {}).items() if k in EDITABLE}
        self.cfg = dataclasses.replace(self.base_cfg, **over) if over else self.base_cfg

    def mode(self):
        """Paper/Live switch from the dashboard wins; .env TRADING_MODE is only the default."""
        m = db.get(self.c, "trading_mode") or self.cfg.trading_mode
        return "live" if m == "live" else "paper"

    def refresh_trader(self):
        """Load (or reload) the Kalshi API key saved from the dashboard, without restarting."""
        if self._injected:
            return
        info = db.get(self.c, "kalshi_key")
        if not info and self.cfg.api_key_id and self.cfg.private_key_path:
            info = {"key_id": self.cfg.api_key_id, "path": self.cfg.private_key_path,
                    "demo": self.cfg.demo, "version": "env"}
        version = info.get("version") if info else None
        if version == self._key_version:
            return
        self._key_version = version
        self.trader = None
        if not info:
            return
        try:
            kcfg = dataclasses.replace(self.cfg, api_key_id=info["key_id"], private_key_path=info["path"],
                                       demo=bool(info.get("demo")))
            self.trader = KalshiTrader(kcfg)
            self.demo = kcfg.demo
            print(f"[engine] Kalshi key loaded ({'demo' if self.demo else 'real money'} account)")
        except Exception as e:
            self.err(f"Kalshi key could not be loaded: {e}")

    def watch_mode(self):
        m = self.mode()
        if self._last_mode is not None and m != self._last_mode:
            self.alerts.send(f"Bot switched to {m.upper()} mode."
                             + (" Real orders only for approved markets." if m == "live" else ""), force=True)
        self._last_mode = m

    def live_enabled(self, asset):
        return (self.mode() == "live" and self.trader is not None
                and not self.killed() and self.gate_status.get(asset, {}).get("passed", False))

    # ---------------- cycle steps ----------------
    def discover(self):
        if time.time() - self.last_discover < self.cfg.discover_every_min * 60 and self.series:
            return
        found = self.pub.discover()
        if found:
            self.series = found
            self.last_discover = time.time()
            print(f"[engine] watching {len(found)} markets: {', '.join(sorted(found))}")

    def prices(self):
        out = {}
        for asset in {v["asset"] for v in self.series.values()}:
            spec = ASSETS[asset]
            px = self.price_fn(spec["feed"], spec["symbol"], self.cfg.vol_lookback_min)
            off = self.basis_offset(asset) if px else 0.0
            if px and off:
                # shift our live price onto the level Kalshi settles on (e.g. PAXG -> Kalshi gold)
                px = dict(px, price=px["price"] + off, closes=[c + off for c in px.get("closes") or []],
                          offset=off)
            out[asset] = px
        return out

    GAP_WINDOWS = 6     # gap correction follows the last 6 windows (~90 min) so it keeps up when the gap moves

    GAP_JUMP_MULT = 2.5   # gap may wobble up to 2.5x the asset's accuracy limit between windows

    def gap_unstable(self, asset):
        """True while Kalshi's target vs our price gap is jumping (e.g. Kalshi rolls to a new gold contract).
        Trading on a moving gap shows fake bargains, so the asset waits until 3 windows agree."""
        if not ASSETS.get(asset, {}).get("basis_correct"):
            return False
        hist = (db.get(self.c, f"{asset.lower()}_accuracy") or [])[-3:]
        if len(hist) < 3:
            return False
        pct = ASSETS[asset].get("max_err_pct") or self.cfg.gate_max_price_err_pct_gold
        limit = self.GAP_JUMP_MULT * pct / 100 * abs(hist[-1].get("kalshi") or 0)
        diffs = [h["diff"] for h in hist]
        return limit > 0 and (max(diffs) - min(diffs)) > limit

    def basis_offset(self, asset, last=None, min_checks=3):
        """Typical gap between Kalshi's target and our price, learned every window (median, robust)."""
        if not ASSETS.get(asset, {}).get("basis_correct"):
            return 0.0
        hist = (db.get(self.c, f"{asset.lower()}_accuracy") or [])[-(last or self.GAP_WINDOWS):]
        if len(hist) < min_checks:
            return 0.0
        return round(-statistics.median(h["diff"] for h in hist), 2)

    def settle_avg_min(self, asset, series):
        """Minutes of averaging in Kalshi's settlement: from config, else read from the market rules."""
        spec = ASSETS.get(asset, {})
        if "settle_avg_sec" in spec:
            return spec["settle_avg_sec"] / 60
        rules = (self.rules.get(series) or "").lower()
        return 1.0 if "average" in rules else 0.0

    def evaluate(self, m, series_ticker, info, px):
        cfg = self.cfg
        close = parse_time(m.get("close_time"))
        mins = (close - datetime.now(timezone.utc)).total_seconds() / 60 if close else None
        q = quote(m)
        usd = up_side(m)
        target = m.get("floor_strike") if usd == "yes" else m.get("cap_strike")
        pos = db.window_trade(self.c, "paper", m["ticker"])
        row = {"asset": info["asset"], "series": series_ticker, "ticker": m["ticker"],
               "strike": strike_text(m), "target": target,
               "close_ts": close.timestamp() if close else None, "minutes_left": mins,
               "spot": px["price"] if px else None, "yes_ask": q["yes_ask"], "no_ask": q["no_ask"],
               "src": src_label(px),
               "up_side": usd,
               "direction": None, "mom_z": None, "conf": None, "fair": None, "fair_base": None,
               "side": None, "price": None, "size": None, "edge": None,
               "status": "WAITING", "note": "", "signal": False,
               "position": ({"side": pos["side"], "price": pos["price"], "status": pos["status"],
                             "pnl": pos["pnl"]} if pos else None)}

        def blocked(note):
            row["status"] = "IN TRADE" if pos else "BLOCKED"
            row["note"] = note
            return row

        if mins is None:
            return blocked("no close time")
        if usd is None:
            return blocked("not an up/down market")
        if target is None:
            return blocked("target price not set yet")
        if not px and ASSETS.get(info["asset"], {}).get("feed") == "schwab" \
                and not schwab.status(self.cfg.key_dir)["connected"]:
            return blocked("needs live futures price — tap Connect Schwab below")
        if not px:
            feed = prices.schwab_feed(start=False) if ASSETS.get(info["asset"], {}).get("feed") == "schwab" else None
            if feed and feed.last_error:
                return blocked(f"Schwab price problem: {feed.last_error[:140]}")
            return blocked("price feed down" + (f" (Schwab: {feed.status})" if feed else ""))
        if not px.get("sigma_1m"):
            return blocked("building price history (about 11 min after a restart)")
        if self.gap_unstable(info["asset"]):
            return blocked("price gap vs Kalshi is jumping — waiting until 3 windows agree")
        if px["age_sec"] > cfg.max_price_age_sec:
            return blocked(f"price {px['age_sec'] / 60:.0f} min delayed — unsafe")
        mom = momentum(px["price"], px.get("closes"), px["sigma_1m"], cfg.mom_lookback_min)
        if not mom:
            return blocked("not enough price history")

        drift = cfg.mom_weight * mom["drift_1m"]
        # Kalshi settles on an average of the last N seconds, which is less jumpy than one tick:
        # for a final 1-minute average, the uncertainty equals that of (minutes left - 2/3 minute).
        avg_min = self.settle_avg_min(info["asset"], series_ticker)
        mins_eff = max(0.05, mins - (2 / 3) * avg_min) if avg_min else mins
        fair = fair_yes(m, px["price"], px["sigma_1m"], mins_eff, cfg.vol_mult, drift)
        base = fair_yes(m, px["price"], px["sigma_1m"], mins_eff, cfg.vol_mult, 0.0)
        if fair is None:
            return blocked("cannot price this market")
        side = usd if mom["dir"] == "UP" else ("no" if usd == "yes" else "yes")
        e = edges(fair, q, info.get("fee_multiplier", 1.0), cfg.slippage).get(side)
        row.update(direction=mom["dir"], mom_z=mom["z"], fair=fair, fair_base=base, side=side,
                   conf=fair if side == "yes" else 1 - fair,
                   price=q[f"{side}_ask"] or None, size=q[f"{side}_ask_size"], edge=e)

        # Maker and early-exit tests retired Nov 14 (both lost more than the plain strategy).
        if 0.5 <= mins <= 14.5 and row["close_ts"]:          # each strategy test applies its own time window
            self.run_variants(m, info, q, px, mom, mins, mins_eff, usd, row["close_ts"])

        if self.main_strategy() != "A" and not pos:
            return self._evaluate_main_variant(row, m, info, q, px, mom, mins, mins_eff, usd)
        if pos:
            row["status"], row["note"] = "IN TRADE", f"holding {pos['side'].upper()} @ {pos['price']:.2f}"
        elif mins > cfg.entry_start_min:
            row["status"], row["note"] = "WAITING", f"trading opens in {mmss(mins - cfg.entry_start_min)}"
        elif mins < cfg.entry_end_min:
            row["status"], row["note"] = "CLOSED", f"no new trades under {mmss(cfg.entry_end_min)}"
        elif info["asset"] in self.paused():
            row["status"], row["note"] = "WAITING", "paused by you — strategy tests still run"
        elif not self.trading_hours_open():
            row["status"], row["note"] = "WAITING", f"outside trading hours ({self.hours_text()} Central)"
        elif abs(mom["z"]) < cfg.mom_min_z:
            row["status"], row["note"] = "SETUP FORMING", f"momentum weak ({abs(mom['z']):.2f} / {cfg.mom_min_z:g})"
        elif cfg.mom_max_z and abs(mom["z"]) > cfg.mom_max_z:
            row["status"], row["note"] = "SETUP FORMING", f"move too big — likely to reverse ({abs(mom['z']):.2f} > {cfg.mom_max_z:g})"
        elif mom["r1"] * mom["drift_1m"] < 0:
            row["status"], row["note"] = "SETUP FORMING", "momentum fading — last minute reversed"
        elif e is None or not row["price"]:
            row["status"], row["note"] = "SETUP FORMING", "no sellers on that side"
        elif not (cfg.min_price <= row["price"] <= cfg.max_price):
            row["status"], row["note"] = "SETUP FORMING", f"price {row['price']:.2f} outside {cfg.min_price:g}–{cfg.max_price:g}"
        elif row["size"] < cfg.min_ask_size:
            row["status"], row["note"] = "SETUP FORMING", "too few contracts offered"
        elif e < cfg.min_edge:
            row["status"], row["note"] = "SETUP FORMING", f"price too high for the odds (edge {e:+.2f})"
        else:
            row["status"], row["signal"] = "TRADE", True
            row["note"] = f"{mom['dir']} setup confirmed, edge {e:+.2f}"
        return row

    def _evaluate_main_variant(self, row, m, info, q, px, mom, mins, mins_eff, usd):
        v, p, t = self.main_decision(m, info, q, px, mom, mins, mins_eff, usd, row["close_ts"])
        lo, hi = p["win"]
        name = f'{v["id"]} {v["name"]}'
        if mins > hi:
            row["status"], row["note"] = "WAITING", f"{name}: trading opens in {mmss(mins - hi)}"
        elif mins < lo:
            row["status"], row["note"] = "CLOSED", f"{name}: no new trades under {mmss(lo)}"
        elif info["asset"] in self.paused():
            row["status"], row["note"] = "WAITING", "paused by you — strategy tests still run"
        elif not self.trading_hours_open():
            row["status"], row["note"] = "WAITING", f"outside trading hours ({self.hours_text()} Central)"
        elif not t:
            row["status"], row["note"] = "SETUP FORMING", f"{name}: waiting for its setup"
        else:
            side = t["side"]
            fair = t["fair"] if t.get("fair") is not None else row["fair"]
            row.update(side=side, direction=t["direction"], price=round(t["price"] - self.cfg.slippage, 4),
                       size=q[f"{side}_ask_size"], edge=t["edge"], conf=fair if side == "yes" else 1 - fair,
                       status="TRADE", signal=True,
                       note=f'{name}: {t["direction"]} — buy {side.upper()} @ {t["price"] - self.cfg.slippage:.2f}')
        return row

    def act(self, r, info):
        fee_mult = info.get("fee_multiplier", 1.0)
        base = dict(ts=time.time(), asset=r["asset"], series=r["series"], ticker=r["ticker"], side=r["side"],
                    fair=round(r["fair"], 4), fair_base=round(r["fair_base"], 4), direction=r["direction"],
                    mom_z=round(r["mom_z"], 3), close_ts=r["close_ts"], edge=round(r["edge"], 4),
                    minutes_left=round(r["minutes_left"], 2), spot=r["spot"], strike=r["strike"],
                    src=r.get("src"))
        live = self.live_enabled(r["asset"])
        if not db.has_window(self.c, "paper", r["asset"], r["close_ts"]):
            price = round(min(0.99, r["price"] + self.cfg.slippage), 4)  # paper assumes 1c worse fill
            if db.record_trade(self.c, mode="paper", price=price, contracts=1,
                               fee=taker_fee(price, 1, fee_mult), **base):
                arrow = "▲" if r["direction"] == "UP" else "▼"
                self.alerts.send(f"{arrow} {r['asset']} {r['direction']}: buy {r['side'].upper()} @{r['price']:.2f} | "
                                 f"odds {r['conf'] * 100:.0f}% | {mmss(r['minutes_left'])} left | "
                                 f"target {r['target']:,} now {r['spot']:,.2f} [{'LIVE' if live else 'paper'}]",
                                 key=f"{r['asset']}:{r['close_ts']}")
        if not live or db.has_window(self.c, "live", r["asset"], r["close_ts"]):
            return
        cfg = self.cfg
        n = int(min(cfg.max_contracts_per_trade, math.floor(cfg.max_dollars_per_trade / r["price"]), r["size"]))
        if n < 1:
            return
        cost = n * r["price"] + taker_fee(r["price"], n, fee_mult)
        ok, why = self.live_risk_ok(cost)
        if not ok:
            r["note"] += f" · live blocked: {why}"
            return
        try:
            fill = self.trader.buy(r["ticker"], r["side"], r["price"], n)
        except Exception as e:
            self.err(f"order failed {r['ticker']}: {e}")
            return
        if fill["filled"] >= 1:
            db.record_trade(self.c, mode="live", price=fill["fill_price"], contracts=fill["filled"],
                            fee=round(fill["fee"], 4), order_id=fill["order_id"], **base)
            self.alerts.send(f"LIVE FILLED: {r['asset']} {r['direction']} {r['side'].upper()} "
                             f"{fill['filled']:.0f} @ {fill['fill_price']:.2f}", force=True)
        else:
            r["note"] += " · live order not filled (price moved)"

    # ---------------- early-exit test (record only, never changes a trade) ----------------
    EXIT_MIN_LEFT = 0.5          # stop checking in the last 30 seconds
    EXIT_BUFFER = 0.01           # sell only if selling beats holding by at least 1c
    EXIT_RULES = {"model": None, "calibrated": 0.35}   # rule -> calibration weight (None = raw bot odds)

    def check_exits(self, pos, q, fair, mins):
        """Would selling now beat holding? Uses the bot's odds for the side we hold."""
        if pos["mode"] != "paper" or not q.get("yes_ask") or not q.get("no_ask"):
            return
        side = pos["side"]
        bid = (1 - q["no_ask"]) if side == "yes" else (1 - q["yes_ask"])   # what a buyer pays us now
        sell = round(bid - self.cfg.slippage, 4)                            # same 1c caution as buying
        if sell <= 0.01:
            return
        fee = taker_fee(sell, 1)
        mid = (q["yes_ask"] + 1 - q["no_ask"]) / 2
        for rule, k in self.EXIT_RULES.items():
            f = fair if k is None else mid + k * (fair - mid)
            p_hold = f if side == "yes" else 1 - f
            if sell - fee > p_hold + self.EXIT_BUFFER:
                reason = "take profit" if sell > pos["price"] else "cut loss"
                pnl = round(sell - pos["price"] - pos["fee"] - fee, 4)
                db.exit_record(self.c, trade_id=pos["id"], rule=rule, ts=time.time(), sell_price=sell, fee=fee,
                               pnl=pnl, hold_odds=round(p_hold, 4), minutes_left=round(mins, 2), reason=reason)

    def exit_stats(self):
        since = db.get(self.c, "exit_since") or 0
        trades = [t for t in db.settled(self.c, "paper") if t["ts"] >= since]
        ex = {}
        for e in db.exits_all(self.c):
            ex.setdefault(e["rule"], {})[e["trade_id"]] = e
        out = [{"rule": "hold", "name": "Hold to settlement (now)", "trades": len(trades), "exits": 0,
                "pnl": round(sum(t["pnl"] for t in trades), 2), "saved": 0, "gave_up": 0}]
        names = {"model": "Sell early — bot odds", "calibrated": "Sell early — calibrated odds"}
        for rule in self.EXIT_RULES:
            mine = ex.get(rule, {})
            total = saved = gave = 0.0
            n = 0
            for t in trades:
                e = mine.get(t["id"])
                if e:
                    n += 1
                    total += e["pnl"]
                    if t["status"] == "lost":
                        saved += e["pnl"] - t["pnl"]
                    else:
                        gave += t["pnl"] - e["pnl"]
                else:
                    total += t["pnl"]
            out.append({"rule": rule, "name": names[rule], "trades": len(trades), "exits": n,
                        "pnl": round(total, 2), "saved": round(saved, 2), "gave_up": round(gave, 2)})
        return out

    # ---------------- maker test: resting limit bids (paper only) ----------------
    MAKER_FLOOR = 0.50          # Burt: no resting bids under 50c
    MAKER_MAX_SPREAD = 0.18     # skip if the book is too wide
    MAKER_MIN_SIZE = 10         # skip if top of book is too thin
    MAKER_CANCEL_EXTRA = 0.5    # cancel unfilled bids 30s before the 2:00 no-trade line

    def run_maker(self, m, info, q, fair, mom, mins, usd, close_ts):
        cfg, asset = self.cfg, info["asset"]
        o = db.maker_window(self.c, asset, close_ts)
        if o and o["status"] == "resting":
            side = o["side"]
            ask = q[f"{side}_ask"]
            if mins < cfg.entry_end_min + self.MAKER_CANCEL_EXTRA:
                db.maker_update(self.c, o["id"], status="cancelled")          # cancels are free
            elif ask and ask <= o["limit_price"] - 0.01:
                # conservative fill: only when sellers come THROUGH our price (we may not be first in line)
                db.maker_update(self.c, o["id"], status="filled", fill_ts=time.time(),
                                fee=taker_fee(o["limit_price"], 1, info.get("maker_fee_multiplier", 0.0))
                                if info.get("maker_fee_multiplier") else 0.0)
            return
        if o or not (cfg.entry_end_min + self.MAKER_CANCEL_EXTRA <= mins <= cfg.entry_start_min):
            return
        if not self.trading_hours_open() or asset in self.paused():   # same rules as the main strategy
            return
        if abs(mom["z"]) < cfg.mom_min_z or mom["r1"] * mom["drift_1m"] < 0:
            return
        if cfg.mom_max_z and abs(mom["z"]) > cfg.mom_max_z:
            return
        side = usd if mom["dir"] == "UP" else ("no" if usd == "yes" else "yes")
        other = "no" if side == "yes" else "yes"
        ask, ask_size = q[f"{side}_ask"], q[f"{side}_ask_size"]
        bid, bid_size = (1 - q[f"{other}_ask"]) if q[f"{other}_ask"] else 0.0, q[f"{other}_ask_size"]
        if not ask or bid <= 0 or ask - bid > self.MAKER_MAX_SPREAD:
            return
        if min(ask_size or 0, bid_size or 0) < self.MAKER_MIN_SIZE:
            return
        p_side = fair if side == "yes" else 1 - fair
        limit = round(min(bid + 0.01, p_side - cfg.min_edge, cfg.max_price), 2)   # join/improve the bid, never chase
        if limit >= ask:
            limit = round(ask - 0.01, 2)                                        # stay a maker
        if limit < max(self.MAKER_FLOOR, cfg.min_price):
            return
        db.maker_record(self.c, ts=time.time(), asset=asset, ticker=m["ticker"], close_ts=close_ts, side=side,
                        direction=mom["dir"], limit_price=limit, ask_at_post=ask, fair=round(fair, 4),
                        mom_z=round(mom["z"], 3), minutes_left=round(mins, 2))

    def maker_stats(self):
        since = db.get(self.c, "maker_since") or 0
        rows = [r for r in db.maker_all(self.c) if r["ts"] >= since]
        done = [r for r in rows if r["status"] in ("won", "lost")]
        a_trades = {(t["asset"], t["close_ts"]): t for t in db.settled(self.c, "paper") if t["ts"] >= since}
        a_same = [a_trades[(r["asset"], r["close_ts"])] for r in done if (r["asset"], r["close_ts"]) in a_trades]
        wins = sum(r["status"] == "won" for r in done)
        pnl = sum(r["pnl"] for r in done)
        a_all = list(a_trades.values())
        return {"posted": len(rows), "filled": sum(r["status"] in ("filled", "won", "lost") for r in rows),
                "cancelled": sum(r["status"] == "cancelled" for r in rows),
                "resting": sum(r["status"] == "resting" for r in rows),
                "fill_rate": round(100 * sum(r["status"] in ("filled", "won", "lost") for r in rows)
                                   / max(1, sum(r["status"] != "resting" for r in rows)), 1),
                "settled": len(done), "win_rate": round(100 * wins / len(done), 1) if done else None,
                "pnl": round(pnl, 2), "per_trade": round(pnl / len(done), 3) if done else None,
                "avg_price": round(sum(r["limit_price"] for r in done) / len(done), 3) if done else None,
                "a_same_n": len(a_same), "a_same_pnl": round(sum(t["pnl"] for t in a_same), 2),
                "a_all_n": len(a_all), "a_all_pnl": round(sum(t["pnl"] for t in a_all), 2),
                "a_per_trade": round(sum(t["pnl"] for t in a_all) / len(a_all), 3) if a_all else None}

    def run_variants(self, m, info, q, px, mom, mins, mins_eff, usd, close_ts):
        fee_mult = info.get("fee_multiplier", 1.0)
        self.manage_variant_exits(m, q, mins, fee_mult)
        for v in variants.VARIANTS:
            p = variants.params(self.cfg, v)
            if p.get("cooldown"):
                prev = self.c.execute("SELECT status FROM shadow WHERE variant=? AND asset=? AND close_ts=?",
                                      (v["id"], info["asset"], close_ts - 900)).fetchone()
                p["_lost_last"] = bool(prev and prev["status"] == "lost")
            t = variants.decide(p, m, q, px, mom, mins, mins_eff, usd, fee_mult)
            if t:
                db.shadow_record(self.c, ts=time.time(), variant=v["id"], asset=info["asset"],
                                 ticker=m["ticker"], close_ts=close_ts, **t)

    def manage_variant_exits(self, m, q, mins, fee_mult):
        """Tests with a managed exit (K): sell at the take-profit bid, or at the bid when time runs low."""
        rules = {v["id"]: v["over"] for v in variants.VARIANTS if v["over"].get("tp") or v["over"].get("time_exit")}
        if not rules or not q.get("yes_ask") or not q.get("no_ask"):
            return
        for r in self.c.execute("SELECT * FROM shadow WHERE status='open' AND ticker=?", (m["ticker"],)).fetchall():
            rule = rules.get(r["variant"])
            if not rule:
                continue
            bid = (1 - q["no_ask"]) if r["side"] == "yes" else (1 - q["yes_ask"])
            sell = round(bid - self.cfg.slippage, 4)
            if (rule.get("tp") and sell >= rule["tp"]) or (rule.get("time_exit") and mins <= rule["time_exit"]):
                if sell <= 0:
                    continue
                pnl = round(sell - r["price"] - r["fee"] - taker_fee(sell, 1, fee_mult), 4)
                self.c.execute("UPDATE shadow SET status=?, pnl=?, settled_ts=? WHERE id=?",
                               ("won" if pnl > 0 else "lost", pnl, time.time(), r["id"]))
                self.c.commit()

    def settle_open(self):
        open_t = db.open_trades(self.c)
        open_s = db.shadow_open(self.c)
        open_m = db.maker_open(self.c)
        if not open_t and not open_s and not open_m:
            return
        tickers = sorted({t["ticker"] for t in open_t} | {t["ticker"] for t in open_s} | {t["ticker"] for t in open_m})
        try:
            mk = {m["ticker"]: m for m in self.pub.markets_by_tickers(tickers)}
        except Exception as e:
            self.err(f"settlement check failed: {e}")
            return
        for t in open_t:
            m = mk.get(t["ticker"])
            if not m:
                continue
            res = (m.get("result") or "").lower()
            if res in ("yes", "no"):
                db.settle(self.c, t["id"], res)
                won = res == t["side"]
                if t["mode"] == "live":
                    self.alerts.send(f"LIVE {'WON' if won else 'LOST'}: {t['asset']} {t['direction'] or ''} "
                                     f"{t['side'].upper()} @{t['price']:.2f}", force=True)
            elif m.get("status") in ("finalized", "settled"):
                db.void(self.c, t["id"])
        for t in open_s:
            m = mk.get(t["ticker"])
            if not m:
                continue
            res = (m.get("result") or "").lower()
            if res in ("yes", "no"):
                db.shadow_settle(self.c, t["id"], res)
            elif m.get("status") in ("finalized", "settled"):
                db.shadow_void(self.c, t["id"])
        for o in open_m:
            m = mk.get(o["ticker"])
            if not m:
                continue
            res = (m.get("result") or "").lower()
            if res in ("yes", "no"):
                won = res == o["side"]
                db.maker_update(self.c, o["id"], status="won" if won else "lost", settled_ts=time.time(),
                                pnl=round((1 - o["limit_price"] if won else -o["limit_price"]) - o["fee"], 4))
            elif m.get("status") in ("finalized", "settled"):
                db.maker_update(self.c, o["id"], status="void", pnl=0, settled_ts=time.time())
        self.check_loss_streak()

    TIME_GATES = ("Enough trades", "Days tested")

    def days_to_pass(self, checks, s):
        """Days until this market could pass every gate, if all non-time gates already pass. Else None."""
        if not all(c["ok"] for c in checks if c["name"] not in self.TIME_GATES):
            return None
        n, days = s["n"], s["days"]
        rate = n / max(days, 0.5)
        need_days = max(0.0, self.cfg.gate_min_days - days)
        need_trades = max(0, self.cfg.gate_min_trades - n) / rate if rate else float("inf")
        return round(max(need_days, need_trades), 1)

    def funding_heads_up(self, asset, days_left):
        """Text once when a market is ~3 days from qualifying for live trading."""
        key = f"fund_alert_{asset}"
        if days_left is not None and 0 < days_left <= 3:
            if not db.get(self.c, key):
                db.put(self.c, key, time.time())
                self.alerts.send(f"HEADS-UP: {ASSET_LABEL.get(asset, asset)} could pass all approval gates in about "
                                 f"{days_left:.0f} day{'s' if round(days_left) != 1 else ''}. If you want it to trade live, "
                                 f"put $200 in your Kalshi account now. (Nothing trades live until you flip LIVE.)",
                                 force=True)
        elif days_left is None or days_left > 5:
            db.put(self.c, key, None)        # fell back: allow a fresh heads-up later

    def update_gates(self):
        for asset in [a for a in ASSET_ORDER if a in {v["asset"] for v in self.series.values()} | {"BTC"}]:
            acc = self.accuracy_stats(asset) if asset in ACCURACY_ASSETS else None
            limit = ASSETS[asset].get("max_err_pct") or (
                self.cfg.gate_max_price_err_pct_gold if asset == "GOLD" else self.cfg.gate_max_price_err_pct)
            passed, checks, s = gates.evaluate(db.settled(self.c, "paper", asset), self.cfg, accuracy=acc,
                                               max_err_pct=limit)
            was = self.gate_status.get(asset, {}).get("passed")
            days_left = self.days_to_pass(checks, s) if not passed else 0.0
            self.gate_status[asset] = {"passed": passed, "checks": checks, "stats": s,
                                       "days_left": days_left, "near": bool(days_left is not None and 0 < days_left <= 3)}
            self.funding_heads_up(asset, days_left)
            if passed and was is False:
                self.alerts.send(f"{asset} PASSED all approval gates. "
                                 f"{'Live trading active.' if self.mode() == 'live' else 'Flip the switch to LIVE on the dashboard to trade it.'}",
                                 force=True)
            if was and not passed:
                self.alerts.send(f"{asset} FAILED a gate. Back to paper only.", force=True)

    def publish(self, rows, prices):
        balance = None
        if self.trader:
            try:
                balance = self.trader.balance()
            except Exception as e:
                self.err(f"balance: {e}")
        # one card per asset: the window closing soonest
        cards = {}
        live_rows = [r for r in rows if r["minutes_left"] is not None and r["minutes_left"] > 0.05]
        for r in sorted(live_rows, key=lambda r: r["minutes_left"]):
            cards.setdefault(r["asset"], r)
        for asset in sorted({v["asset"] for v in self.series.values()}):
            cards.setdefault(asset, {"asset": asset, "status": "NO MARKET",
                                     "note": "no 15-min window open (market hours?)",
                                     "spot": (prices.get(asset) or {}).get("price")})
        order = {a: i for i, a in enumerate(ASSET_ORDER)}
        ASSETS_BY_SERIES.update({k: v["asset"] for k, v in self.series.items()})
        for c in cards.values():
            c["label"] = ASSET_LABEL.get(c["asset"], c["asset"])
        db.put(self.c, "state", {
            "ts": time.time(),
            "mode": self.mode(),
            "demo": self.demo,
            "live_ready": self.trader is not None,
            "killed": self.killed(),
            "kill_reason": db.get(self.c, "kill_reason", ""),
            "balance": balance,
            "cards": sorted(cards.values(), key=lambda c: order.get(c["asset"], 9)),
            "gates": self.gate_status,
            "prices": {a: ({"price": p["price"], "age_sec": round(p["age_sec"]), "sources": p.get("sources"),
                            "max_sources": p.get("max_sources"), "offset": p.get("offset"),
                            "spread": p.get("spread"), "source": p.get("source")} if p else None)
                       for a, p in prices.items()},
            "errors": self.errors,
            "accuracy": {a: self.accuracy_stats(a) for a in ACCURACY_ASSETS},
            "schwab": self.schwab_status(),
            "rules": {ASSETS_BY_SERIES.get(k, k): v[:300] for k, v in self.rules.items()},
            **self._variant_state(),
            "main_strategy": self.main_strategy(),

            "paused": sorted(self.paused()),
            "rule_test": self.rule_test(),
            "settings": {"entry_start": self.cfg.entry_start_min, "entry_end": self.cfg.entry_end_min,
                         "min_edge": self.cfg.min_edge, "mom_min_z": self.cfg.mom_min_z,
                         **{k: getattr(self.cfg, k) for k in EDITABLE},
                         "max_dollars": self.cfg.max_dollars_per_trade, "max_daily_loss": self.cfg.max_daily_loss},
        })

    def schwab_status(self):
        st = schwab.status(self.cfg.key_dir)
        feed = prices.schwab_feed(start=False)
        st["feed"] = feed.status if feed else "idle"
        st["error"] = feed.last_error if feed else None
        # text a reminder once per login when under 1 day is left
        if st["connected"] and st["days_left"] is not None and st["days_left"] < 1:
            if db.get(self.c, "schwab_warned") != st.get("login_ts"):
                db.put(self.c, "schwab_warned", st.get("login_ts"))
                self.alerts.send("Schwab login expires within 24 hours. Open the bot dashboard and tap "
                                 "'Log in to Schwab' to keep Silver/Oil/Gas prices live.", force=True)
        return st

    def sampler(self, asset):
        return self._comp_override.get(asset) or prices.composite(asset, start=False)

    def check_price_accuracy(self, m, asset):
        """Kalshi's target for a window = its settlement price just before the window opened.
        Compare our (uncorrected) 60-sec average for the same moment. Runs once per window."""
        comp = self.sampler(asset)
        t = m.get("ticker")
        if not comp or t in self._checked_open or m.get("floor_strike") is None:
            return
        opened = parse_time(m.get("open_time"))
        if not opened or time.time() < opened.timestamp() + 5:
            return
        self._checked_open.add(t)
        ours, n = comp.avg(opened.timestamp(), 60)
        if ours is None or n < 15:          # bot wasn't running long enough before this window
            return
        kalshi = float(m["floor_strike"])
        key = f"{asset.lower()}_accuracy"
        rec = {"ts": opened.timestamp(), "ticker": t, "ours": round(ours, 2), "kalshi": kalshi,
               "diff": round(ours - kalshi, 2), "pct": round((ours - kalshi) / kalshi * 100, 4), "n": n}
        hist = (db.get(self.c, key) or [])
        if not any(h["ticker"] == t for h in hist):
            db.put(self.c, key, (hist + [rec])[-500:])

    def accuracy_stats(self, asset="BTC", last=96):
        """Error vs Kalshi's target AFTER our correction (BTC: none; GOLD: learned gap removed)."""
        hist = (db.get(self.c, f"{asset.lower()}_accuracy") or [])[-last:]
        if not hist:
            return {"n": 0}
        corr, res = 0.0, [h["diff"] for h in hist]
        if ASSETS.get(asset, {}).get("basis_correct"):
            # honest error: each window vs the correction the bot actually had at that moment
            # (median of the windows before it), so a moving gap shows up as error
            res = []
            for i, h in enumerate(hist):
                prev = hist[max(0, i - self.GAP_WINDOWS):i]
                if len(prev) >= 3:
                    res.append(h["diff"] - statistics.median(p["diff"] for p in prev))
            res = res or [0.0]
            corr = statistics.median(h["diff"] for h in hist[-self.GAP_WINDOWS:])
        lvl = hist[-1]["kalshi"]
        mae = sum(abs(x) for x in res) / len(res)
        return {"n": len(hist), "mae": round(mae, 2), "mae_pct": round(mae / lvl * 100, 4),
                "bias": round(sum(res) / len(res), 2), "worst": round(max(abs(x) for x in res), 2),
                "gap": round(-corr, 2), "last": hist[-1]}

    def cycle(self):
        self.apply_settings()
        self.refresh_trader()
        self.watch_mode()
        self.discover()
        px = self.prices()
        self.settle_open()
        self.update_gates()
        rows = []
        for st, info in self.series.items():
            try:
                markets = self.pub.open_markets(st, self.cfg.max_minutes_to_close)
            except Exception as e:
                self.err(f"{st}: {e}")
                continue
            for m in markets:
                if st not in self.rules and m.get("rules_primary"):
                    self.rules[st] = m["rules_primary"]
                if self.sampler(info["asset"]):
                    self.check_price_accuracy(m, info["asset"])
                r = self.evaluate(m, st, info, px.get(info["asset"]))
                if r["signal"]:
                    self.act(r, info)
                rows.append(r)
        self.publish(rows, px)
        return rows

    def run(self):
        self.refresh_trader()
        print(f"[engine] mode={self.mode()} demo={self.demo} kalshi_connected={self.trader is not None}")
        self.alerts.send(f"Kalshi bot started ({self.mode()} mode).", force=True)
        while True:
            t0 = time.time()
            try:
                self.cycle()
            except Exception as e:
                self.err(f"cycle error: {e}")
                traceback.print_exc()
            time.sleep(max(1, self.cfg.poll_seconds - (time.time() - t0)))


if __name__ == "__main__":
    Engine(Config()).run()
