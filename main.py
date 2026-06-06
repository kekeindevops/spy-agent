"""
SPY Strat Options Trading Agent
--------------------------------
Receives TradingView webhook alerts from Strat Assistant + VWAP indicators,
applies filtering rules, selects ATM SPY options, and places trades via
the Public.com API.

Setup:
  1. pip install flask publicdotcom-py pytz requests
  2. Set PUBLIC_COM_SECRET in environment (or edit config.py)
  3. Run: python main.py
  4. Expose port 5000 via ngrok: ngrok http 5000
  5. Paste ngrok URL into TradingView alert webhook field

TradingView alert message format (paste into Alert > Message):
  {"signal":"{{plot_0}}","close":"{{close}}","vwap":"{{plot_1}}","time":"{{time}}","bar_type":"{{plot_2}}"}

Replace plot_0/plot_1/plot_2 with your actual Strat Assistant output variables.
See README for exact Pine Script variable names.
"""

import asyncio
import logging
import os
import sys
from datetime import datetime, date
from decimal import Decimal

import pytz
import requests
from flask import Flask, request, jsonify

from trader import StratTrader
import config

# ── Logging ──────────────────────────────────────────────────────────────────
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[
        logging.StreamHandler(sys.stdout),
        logging.FileHandler("spy_agent.log"),
    ],
)
log = logging.getLogger(__name__)

# ── Flask app ─────────────────────────────────────────────────────────────────
app = Flask(__name__)
trader = StratTrader()

ET = pytz.timezone("America/New_York")


def is_market_hours() -> bool:
    now = datetime.now(ET)
    if now.weekday() >= 5:
        return False
    market_open = now.replace(hour=9, minute=30, second=0, microsecond=0)
    market_close = now.replace(hour=15, minute=45, second=0, microsecond=0)
    return market_open <= now <= market_close


@app.route("/webhook", methods=["POST"])
def webhook():
    """Receive TradingView alert and process the trade signal."""
    data = request.get_json(force=True, silent=True)
    if not data:
        log.warning("Received empty or non-JSON webhook payload")
        return jsonify({"status": "ignored", "reason": "empty payload"}), 200

    log.info("Webhook received: %s", data)

    if not is_market_hours():
        log.info("Outside market hours — ignoring signal")
        return jsonify({"status": "ignored", "reason": "outside market hours"}), 200

    # Parse the signal payload
    signal = str(data.get("signal", "")).upper().strip()      # "CALL" or "PUT"
    bar_type = str(data.get("bar_type", "")).strip()          # "3", "2u", "2d", "1"
    try:
        close_price = float(data.get("close", 0))
        vwap_price = float(data.get("vwap", 0))
    except (ValueError, TypeError):
        log.warning("Could not parse price fields from payload")
        return jsonify({"status": "ignored", "reason": "bad price data"}), 200

    if signal not in ("CALL", "PUT"):
        return jsonify({"status": "ignored", "reason": f"unknown signal: {signal}"}), 200

    if bar_type not in config.VALID_BAR_TYPES:
        log.info("Bar type %s not in allowed list %s — skipping", bar_type, config.VALID_BAR_TYPES)
        return jsonify({"status": "ignored", "reason": f"bar type {bar_type} not tradeable"}), 200

    # VWAP bias filter
    if close_price > 0 and vwap_price > 0:
        above_vwap = close_price > vwap_price
        if signal == "CALL" and not above_vwap:
            log.info("CALL signal rejected — price %.2f is BELOW VWAP %.2f", close_price, vwap_price)
            return jsonify({"status": "ignored", "reason": "CALL but price below VWAP"}), 200
        if signal == "PUT" and above_vwap:
            log.info("PUT signal rejected — price %.2f is ABOVE VWAP %.2f", close_price, vwap_price)
            return jsonify({"status": "ignored", "reason": "PUT but price above VWAP"}), 200

    log.info("Valid signal: %s | bar_type=%s | close=%.2f | vwap=%.2f",
             signal, bar_type, close_price, vwap_price)

    # Run the async trade in the event loop
    result = asyncio.run(trader.process_signal(signal, close_price))
    return jsonify(result), 200


@app.route("/status", methods=["GET"])
def status():
    """Health check endpoint."""
    return jsonify({
        "status": "running",
        "market_hours": is_market_hours(),
        "current_position": trader.current_position,
        "time_et": datetime.now(ET).isoformat(),
    })


@app.route("/position", methods=["GET"])
def position():
    """Check and update current position P&L."""
    result = asyncio.run(trader.check_position())
    return jsonify(result)


@app.route("/close", methods=["POST"])
def close_position():
    """Manually close the current position."""
    result = asyncio.run(trader.close_position("manual close"))
    return jsonify(result)


if __name__ == "__main__":
    log.info("SPY Strat Agent starting on port %s", config.PORT)
    log.info("Account: %s | Max trade: $%s", config.ACCOUNT_ID, config.MAX_TRADE_DOLLARS)
    app.run(host="0.0.0.0", port=config.PORT, debug=False)
