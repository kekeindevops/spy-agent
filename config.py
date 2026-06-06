"""
Agent configuration. Edit these values to adjust trading behavior.
"""

import os

# ── Brokerage ─────────────────────────────────────────────────────────────────
PUBLIC_COM_SECRET = os.environ.get("PUBLIC_COM_SECRET", "")
ACCOUNT_ID = os.environ.get("PUBLIC_COM_ACCOUNT_ID", "5OF20156")

# ── Risk management ───────────────────────────────────────────────────────────
MAX_TRADE_DOLLARS = 80           # Max $ to spend per trade (1 contract = 100 shares)
MIN_BUYING_POWER = 30            # Don't trade if buying power drops below this
PROFIT_TARGET_PCT = 0.50         # Close at 50% gain (option price doubles = 100% gain on premium)
STOP_LOSS_PCT = 1.00             # Close at 100% loss (full premium lost)
MAX_TRADES_PER_DAY = 3           # Safety cap on daily trades

# ── Signal filters ────────────────────────────────────────────────────────────
# Only trade these Strat bar types (3 = strongest setup)
VALID_BAR_TYPES = {"3", "3T"}

# ── Option selection ──────────────────────────────────────────────────────────
SYMBOL = "SPY"
OPTION_EXPIRY_PREFERENCE = "same_day"   # "same_day" or "next_day"
STRIKE_OFFSET = 1                        # 0 = ATM, 1 = 1 strike OTM, -1 = 1 strike ITM

# ── Server ─────────────────────────────────────────────────────────────────────
PORT = 5000

# ── Monitoring interval (seconds) ─────────────────────────────────────────────
POSITION_CHECK_INTERVAL = 60     # How often to check open position P&L
