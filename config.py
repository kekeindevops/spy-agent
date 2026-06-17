"""
Agent configuration. Edit these values to adjust trading behavior.
"""

import os

# ── Brokerage ─────────────────────────────────────────────────────────────────
PUBLIC_COM_SECRET = os.environ.get("PUBLIC_COM_SECRET", "")
ACCOUNT_ID = os.environ.get("PUBLIC_COM_ACCOUNT_ID", "5OF20156")

# ── Mirror account (husband) ───────────────────────────────────────────────────
MIRROR_SECRET     = os.environ.get("MIRROR_SECRET", "")
MIRROR_ACCOUNT_ID = os.environ.get("MIRROR_ACCOUNT_ID", "")

# ── Market data ───────────────────────────────────────────────────────────────
FINNHUB_API_KEY = os.environ.get("FINNHUB_API_KEY", "")

# ── Robinhood (dual-broker execution) ─────────────────────────────────────────
ROBINHOOD_USERNAME = os.environ.get("ROBINHOOD_USERNAME", "")
ROBINHOOD_PASSWORD = os.environ.get("ROBINHOOD_PASSWORD", "")
ROBINHOOD_ACCOUNT  = os.environ.get("ROBINHOOD_ACCOUNT", "513569905")

# ── Risk management ───────────────────────────────────────────────────────────
MAX_TRADE_DOLLARS = 80           # Max $ to spend per trade (1 contract = 100 shares)

MIN_BUYING_POWER = 30            # Don't trade if buying power drops below this
BREAKEVEN_TRIGGER = 0.20         # At +20%, move stop to breakeven (entry price)
PROFIT_TARGET_PCT = 0.25         # Close fully at +25% gain
STOP_LOSS_PCT     = 0.40         # Safety stop at -40%
MAX_TRADES_PER_DAY = 3           # Safety cap on daily trades

# ── Signal filters ────────────────────────────────────────────────────────────
# Only trade these Strat bar types (3 = strongest setup)
VALID_BAR_TYPES = {"3", "3T"}

# ── Confluence rules ──────────────────────────────────────────────────────────
# Both must pass: pre-market bias + VWAP. Before 9:45 ET compass also required.
COMPASS_SYMBOLS = ["MSFT", "IWM", "QQQ"]

# ── Tradeable symbols ─────────────────────────────────────────────────────────
TRADEABLE_SYMBOLS = ["SPY", "QQQ", "IWM"]

# ── Option selection ──────────────────────────────────────────────────────────
SYMBOL = "SPY"
OPTION_EXPIRY_PREFERENCE = "same_day"   # "same_day" or "next_day"
STRIKE_OFFSET = 1                        # 0 = ATM, 1 = 1 strike OTM, -1 = 1 strike ITM

# ── Time blackout ─────────────────────────────────────────────────────────────
# Block all new trades before this time ET. Format: "HH:MM" or None to disable.
# Example: set to "14:00" on FOMC days to wait for the Fed decision.
NO_TRADE_BEFORE = "14:00"

# ── Server ─────────────────────────────────────────────────────────────────────
PORT = 5000

# ── Monitoring interval (seconds) ─────────────────────────────────────────────
POSITION_CHECK_INTERVAL = 60     # How often to check open position P&L
