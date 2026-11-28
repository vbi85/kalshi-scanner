"""All settings come from environment variables (the .env file on the server)."""
import os
import re
from dataclasses import dataclass, field

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass


def _env(name, default=None):
    v = os.getenv(name)
    return v if v not in (None, "") else default


def _list(name, default):
    return [x.strip() for x in _env(name, default).split(",") if x.strip()]


def _bool(name, default):
    return str(_env(name, default)).lower() in ("1", "true", "yes", "on")


ALWAYS_SERIES = ["KXSILVER15M", "KXETH15M"]     # added Oct 26, 2026 even if an older .env list leaves it out


def _series():
    out = _list("SERIES", "KXBTC15M,KXETH15M,KXGOLD15M,KXSILVER15M,KXWTI15M,KXNATGAS15M")
    return out + [s for s in ALWAYS_SERIES if s not in out]


@dataclass
class Config:
    # ---------- Kalshi ----------
    data_base: str = _env("KALSHI_DATA_BASE", "https://api.elections.kalshi.com/trade-api/v2")
    trade_base: str = _env("KALSHI_TRADE_BASE", "https://external-api.kalshi.com/trade-api/v2")
    demo: bool = _bool("KALSHI_DEMO", "false")      # true -> use demo exchange for orders (fake money)
    api_key_id: str = _env("KALSHI_API_KEY_ID", "")
    private_key_path: str = _env("KALSHI_PRIVATE_KEY_PATH", "")

    # ---------- What to scan ----------
    series: list = field(default_factory=lambda: _series())
    auto_discover: bool = _bool("AUTO_DISCOVER", "false")
    discover_categories: list = field(default_factory=lambda: _list("DISCOVER_CATEGORIES", "Crypto,Commodities"))
    discover_every_min: int = int(_env("DISCOVER_EVERY_MIN", "30"))

    # ---------- Signal rules ----------
    poll_seconds: int = int(_env("POLL_SECONDS", "10"))
    max_minutes_to_close: float = float(_env("MAX_MINUTES_TO_CLOSE", "16"))  # show the current 15-min window
    entry_start_min: float = float(_env("ENTRY_START_MIN", "7.5"))  # no trades until 7:30 or less remains
    entry_end_min: float = float(_env("ENTRY_END_MIN", "2.0"))      # no new trades under 2:00
    mom_lookback_min: int = int(_env("MOM_LOOKBACK_MIN", "5"))      # momentum measured over last 5 min
    mom_min_z: float = float(_env("MOM_MIN_Z", "0.5"))              # minimum momentum strength (std devs)
    mom_weight: float = float(_env("MOM_WEIGHT", "0.25"))           # how much momentum carries forward
    trade_start_hour: float = float(_env("TRADE_START_HOUR", "0"))   # Central time; 0 and 24 = all day
    trade_end_hour: float = float(_env("TRADE_END_HOUR", "24"))
    mom_max_z: float = float(_env("MOM_MAX_Z", "0"))                # 0 = no cap; e.g. 2.0 skips big spikes
    min_edge: float = float(_env("MIN_EDGE", "0.05"))           # $ per contract after fees + slippage
    min_ask_size: float = float(_env("MIN_ASK_SIZE", "5"))
    min_price: float = float(_env("MIN_PRICE", "0.05"))         # skip lottery tickets
    max_price: float = float(_env("MAX_PRICE", "0.90"))         # skip pennies-in-front-of-steamroller
    vol_lookback_min: int = int(_env("VOL_LOOKBACK_MIN", "60"))
    vol_mult: float = float(_env("VOL_MULT", "1.25"))            # fatten tails = more conservative
    slippage: float = float(_env("SLIPPAGE", "0.01"))
    max_price_age_sec: float = float(_env("MAX_PRICE_AGE_SEC", "60"))

    # ---------- Trading mode ----------
    # paper = simulate only. live = place real orders, but ONLY for assets that pass every approval gate.
    # This is only the starting value. The Paper/Live switch on the dashboard overrides it.
    trading_mode: str = _env("TRADING_MODE", "paper").lower()

    # ---------- Approval gates (must ALL pass, per asset, before live trading unlocks) ----------
    gate_min_trades: int = int(_env("GATE_MIN_TRADES", "150"))
    gate_min_days: float = float(_env("GATE_MIN_DAYS", "7"))
    gate_min_profit_factor: float = float(_env("GATE_MIN_PROFIT_FACTOR", "1.25"))
    gate_min_calibration_pts: float = float(_env("GATE_MIN_CALIBRATION_PTS", "3"))
    gate_max_drawdown: float = float(_env("GATE_MAX_DRAWDOWN", "15"))   # $ per 1-contract paper unit
    gate_recent_n: int = int(_env("GATE_RECENT_N", "50"))
    # BTC only: our price must match Kalshi's own target price closely, every window
    gate_min_price_checks: int = int(_env("GATE_MIN_PRICE_CHECKS", "40"))
    gate_max_price_err_pct: float = float(_env("GATE_MAX_PRICE_ERR_PCT", "0.02"))   # 0.02% ≈ $16 at $80k
    gate_max_price_err_pct_gold: float = float(_env("GATE_MAX_PRICE_ERR_PCT_GOLD", "0.05"))  # ≈ $2 at $4,000

    # ---------- Risk caps (live only) ----------
    max_contracts_per_trade: int = int(_env("MAX_CONTRACTS_PER_TRADE", "5"))
    max_dollars_per_trade: float = float(_env("MAX_DOLLARS_PER_TRADE", "10"))
    max_daily_loss: float = float(_env("MAX_DAILY_LOSS", "25"))
    max_open_positions: int = int(_env("MAX_OPEN_POSITIONS", "3"))
    max_trades_per_day: int = int(_env("MAX_TRADES_PER_DAY", "20"))
    live_loss_streak_kill: int = int(_env("LIVE_LOSS_STREAK_KILL", "6"))

    # ---------- Alerts ----------
    alert_methods: list = field(default_factory=lambda: _list("ALERT_METHOD", "console"))
    alert_cooldown_min: float = float(_env("ALERT_COOLDOWN_MIN", "10"))
    max_alerts_per_hour: int = int(_env("MAX_ALERTS_PER_HOUR", "12"))
    smtp_host: str = _env("SMTP_HOST", "smtp.gmail.com")
    smtp_port: int = int(_env("SMTP_PORT", "587"))
    smtp_user: str = _env("SMTP_USER", "")
    smtp_password: str = _env("SMTP_PASSWORD", "")
    sms_gateway_to: str = _env("SMS_GATEWAY_TO", "")
    twilio_sid: str = _env("TWILIO_ACCOUNT_SID", "")
    twilio_token: str = _env("TWILIO_AUTH_TOKEN", "")
    twilio_from: str = _env("TWILIO_FROM", "")
    twilio_to: str = _env("TWILIO_TO", "")

    # ---------- Dashboard ----------
    dash_user: str = _env("DASH_USER", "admin")
    dash_password: str = _env("DASH_PASSWORD", "")
    dash_port: int = int(_env("DASH_PORT", "8080"))

    # ---------- Storage ----------
    db_path: str = _env("DB_PATH", "data/trades.db")
    key_dir: str = _env("KEY_DIR", "keys")          # where the dashboard saves your Kalshi private key

    @property
    def order_base(self):
        return "https://external-api.demo.kalshi.co/trade-api/v2" if self.demo else self.trade_base


# Underlying price feed per asset. Patterns match "<series ticker> <series title>" in lower case.
ASSETS = {
    # BTC uses a BRTI-style blend of 4 exchanges; Kalshi settles on a 60-second average (settle_avg_sec)
    "BTC":    {"patterns": [r"\bbitcoin\b", r"\bkxbtc"],                           "feed": "brti",     "symbol": "BTC-USD",
               "settle_avg_sec": 60},
    "ETH":    {"patterns": [r"\bethereum\b", r"\bkxeth"],                         "feed": "erti",     "symbol": "ETH-USD",
               "settle_avg_sec": 60, "max_err_pct": 0.03},
    # GOLD uses live PAXG (gold-backed token, 24/7) with an automatic correction to Kalshi's gold price
    "GOLD":   {"patterns": [r"\bgold\b", r"\bkxgold"],                             "feed": "paxg",     "symbol": "PAXG-USD",
               "basis_correct": True},
    # SILVER / OIL / NAT GAS use live CME futures from your Schwab account (connect on the dashboard),
    # with the same automatic correction to Kalshi's price and the same accuracy gate as gold.
    "SILVER": {"patterns": [r"\bsilver\b", r"\bkxsilver"],                         "feed": "schwab",   "symbol": "/SI",
               "basis_correct": True, "max_err_pct": 0.05},
    "WTI":    {"patterns": [r"\bwti\b", r"\bkxwti", r"\bcrude\b"],                 "feed": "schwab",   "symbol": "/CL",
               "basis_correct": True, "max_err_pct": 0.05},
    "NATGAS": {"patterns": [r"\bnatural gas\b", r"\bkxnatgas", r"\bhenry hub\b"], "feed": "schwab",   "symbol": "/NG",
               "basis_correct": True, "max_err_pct": 0.10},
}
ASSET_ORDER = ["BTC", "ETH", "GOLD", "SILVER", "WTI", "NATGAS"]
ASSET_LABEL = {"BTC": "BTC", "ETH": "ETH", "GOLD": "GOLD", "SILVER": "SILVER", "WTI": "OIL (WTI)", "NATGAS": "NAT GAS"}
ACCURACY_ASSETS = [a for a in ASSET_ORDER if a in ("BTC", "ETH") or ASSETS[a].get("basis_correct")]

EXCLUDE_PATTERNS = [r"\bsolana\b", r"\bxrp\b", r"\bdoge", r"\bbrent\b",
                    r"\bgasoline\b", r"\bgas prices?\b", r"\bdominance\b"]


def classify_asset(text: str):
    t = (text or "").lower()
    if any(re.search(p, t) for p in EXCLUDE_PATTERNS):
        return None
    for asset, spec in ASSETS.items():
        if any(re.search(p, t) for p in spec["patterns"]):
            return asset
    return None


# Settings you can change from the dashboard (saved on the server, override .env).
# name: (label, min, max, step)
EDITABLE = {
    "mom_min_z":  ("Momentum minimum", 0.0, 5.0, 0.1),
    "mom_max_z":  ("Momentum maximum (0 = no cap)", 0.0, 10.0, 0.1),
    "min_price":  ("Lowest price to buy (¢ as 0.xx)", 0.01, 0.99, 0.01),
    "max_price":  ("Highest price to buy (¢ as 0.xx)", 0.01, 0.99, 0.01),
    "min_edge":   ("Minimum edge ($ per contract)", 0.0, 0.50, 0.01),
    "vol_mult":   ("Volatility multiplier", 0.5, 3.0, 0.05),
    "mom_weight": ("Momentum weight", 0.0, 1.0, 0.05),
    "trade_start_hour": ("Trading starts (hour, Central; 8 = 8 AM)", 0.0, 24.0, 0.5),
    "trade_end_hour":   ("Trading stops (hour, Central; 20 = 8 PM)", 0.0, 24.0, 0.5),
}

# One-time rule changes shipped with updates, applied in order, once per server
# (later edits from the phone Settings panel are kept).
SEED_SETTINGS = [
    {"id": "2026-10-25-momentum-0.8-price-40-75",
     "values": {"mom_min_z": 0.8, "min_price": 0.40, "max_price": 0.75},
     "what": "Momentum 0.8+, prices 40¢–75¢"},
    # Nov 3: 2 weeks of data: 8 AM-8 PM +$1.91 on 202 trades, 8 PM-8 AM -$18.06 on 217
    {"id": "2026-11-03-daytime-8-20",
     "values": {"trade_start_hour": 8.0, "trade_end_hour": 20.0},
     "what": "Daytime only: 8 AM–8 PM Central"},
    # Nov 7: since the Nov 4 fixes BTC +$1.71 and Gold +$2.09; Silver/Oil/Nat Gas -$7.11 combined
    {"id": "2026-11-07-btc-gold-only", "paused": ["SILVER", "WTI", "NATGAS"],
     "what": "Main strategy BTC + Gold only (Silver/Oil/Gas paused)"},
    # Nov 28: L (late conviction) is the only test making money (84% wins over 223 trades)
    {"id": "2026-11-28-main-L", "main_strategy": "L",
     "what": "Main strategy switched to L: Late conviction"},
]
