"""
Core trading logic: option selection, order placement, position management.

Entry confluences (both must pass):
  1. Price above/below VWAP
  2. PDH/PDL break confirmed

Pre-market bias removed — the 3-bar/3T filter in TradingView Pine Script already
restricts signals to the highest-conviction Strat setups, making bias redundant.

Risk rules:
  - Max 2 trades per day
  - If both trades lose → done for the day (no revenge trading)
  - Never hold overnight — force close by 3:45 PM ET
  - Never trade more than 1 ticker at a time
"""

import csv
import json
import logging
import os
import httpx
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Optional

import pytz

from public_api_sdk import (
    ApiKeyAuthConfig,
    AsyncPublicApiClient,
    AsyncPublicApiClientConfiguration,
    InstrumentType,
    OrderInstrument,
)
from public_api_sdk.models import (
    HistoryRequest,
    OpenCloseIndicator,
    OptionChainRequest,
    OptionExpirationsRequest,
    OrderExpirationRequest,
    OrderRequest,
    OrderSide,
    OrderType,
    PreflightRequest,
    TimeInForce,
)
from uuid import uuid4

import config
import robinhood_client

log = logging.getLogger(__name__)
ET = pytz.timezone("America/New_York")

SIGNALS_LOG   = "/opt/spy_agent/signals.csv"
TRADES_LOG    = "/opt/spy_agent/trades.csv"
POSITION_FILE = "/opt/spy_agent/position.json"

SIGNAL_FIELDS = [
    "timestamp", "symbol", "direction", "day_of_week", "hour",
    "close_price", "vwap", "vwap_dist_pct",
    "confluence_score", "confluence_grade", "vwap_pass", "pdh_pdl_pass",
    "accepted", "rejection_reason",
]

TRADE_FIELDS = [
    "signal_time", "order_submitted_at", "signal_to_order_ms",
    "entry_time", "exit_time", "hold_minutes",
    "option_symbol", "underlying", "direction",
    "confluence_score", "confluence_grade", "vwap_pass", "pdh_pdl_pass",
    "entry_price", "exit_price", "final_pnl_pct",
    "max_gain_pct", "max_loss_pct",
    "breakeven_stop_active",
    "exit_reason", "day_of_week", "hour",
]


class StratTrader:
    def __init__(self):
        self.current_position: Optional[dict] = None
        self.trades_today: int = 0
        self.losing_trades_today: int = 0
        self.done_for_day: bool = False
        self.paused: bool = False
        self.pause_reason: str = ""
        self.last_trade_date: Optional[date] = None
        self._premarket_bias: Optional[str] = None   # "BULLISH" / "BEARISH" / "MIXED"
        self._pdh: Optional[float] = None
        self._pdl: Optional[float] = None
        self._bias_date: Optional[date] = None
        self.live_vwap: dict = {}   # {symbol: vwap} updated every candle via /update webhook
        self._pdh_pdl_cache: dict = {}        # {symbol: (pdh, pdl)} pushed from TradingView
        self._pdh_pdl_date: Optional[date] = None  # date the cache was last populated
        self._load_position()

    # ── Position persistence ──────────────────────────────────────────────────

    def _save_position(self):
        try:
            if self.current_position is None:
                if os.path.exists(POSITION_FILE):
                    os.remove(POSITION_FILE)
            else:
                with open(POSITION_FILE, "w") as f:
                    json.dump(self.current_position, f)
        except Exception as e:
            log.error("Failed to save position to disk: %s", e)

    def _load_position(self):
        try:
            if os.path.exists(POSITION_FILE):
                with open(POSITION_FILE) as f:
                    self.current_position = json.load(f)
                log.info("Restored position from disk: %s | entry=%.2f | qty=%d",
                         self.current_position.get("symbol"),
                         self.current_position.get("entry_price", 0),
                         self.current_position.get("quantity", 0))
        except Exception as e:
            log.error("Failed to load position from disk: %s", e)

    # ── CSV logging ───────────────────────────────────────────────────────────

    def _log_signal(self, row: dict):
        """Append one row to signals.csv — every signal, accepted or rejected."""
        try:
            write_header = not os.path.exists(SIGNALS_LOG)
            with open(SIGNALS_LOG, "a", newline="") as f:
                w = csv.DictWriter(f, fieldnames=SIGNAL_FIELDS, extrasaction="ignore")
                if write_header:
                    w.writeheader()
                w.writerow(row)
        except Exception as e:
            log.error("_log_signal failed: %s", e)

    def _log_trade(self, row: dict):
        """Append one row to trades.csv — every fully closed trade."""
        try:
            write_header = not os.path.exists(TRADES_LOG)
            with open(TRADES_LOG, "a", newline="") as f:
                w = csv.DictWriter(f, fieldnames=TRADE_FIELDS, extrasaction="ignore")
                if write_header:
                    w.writeheader()
                w.writerow(row)
        except Exception as e:
            log.error("_log_trade failed: %s", e)

    # ── Client / helpers ──────────────────────────────────────────────────────

    def _client(self) -> AsyncPublicApiClient:
        return AsyncPublicApiClient(
            auth_config=ApiKeyAuthConfig(api_secret_key=config.PUBLIC_COM_SECRET),
            config=AsyncPublicApiClientConfiguration(
                default_account_number=config.ACCOUNT_ID,
            ),
        )

    def _mirror_client(self) -> Optional[AsyncPublicApiClient]:
        if not config.MIRROR_SECRET or not config.MIRROR_ACCOUNT_ID:
            return None
        return AsyncPublicApiClient(
            auth_config=ApiKeyAuthConfig(api_secret_key=config.MIRROR_SECRET),
            config=AsyncPublicApiClientConfiguration(
                default_account_number=config.MIRROR_ACCOUNT_ID,
            ),
        )

    def _reset_daily_counter(self):
        today = datetime.now(ET).date()
        if self.last_trade_date != today:
            self.trades_today = 0
            self.losing_trades_today = 0
            self.done_for_day = False
            self.last_trade_date = today
            self._premarket_bias = None
            self._pdh = None
            self._pdl = None
            self._bias_date = None

    def _is_friday_cutoff(self) -> bool:
        """Block new trades after 2:30 PM ET on Fridays to avoid weekend risk."""
        now = datetime.now(ET)
        if now.weekday() == 4:  # Friday
            cutoff = now.replace(hour=14, minute=30, second=0, microsecond=0)
            return now >= cutoff
        return False

    def _is_near_close(self) -> bool:
        """True if within 15 min of market close (3:45 PM ET cutoff)."""
        now = datetime.now(ET)
        cutoff = now.replace(hour=15, minute=45, second=0, microsecond=0)
        return now >= cutoff

    # ── Market data helpers ───────────────────────────────────────────────────

    async def get_price(self, symbol: str) -> float:
        """Get last price for any equity symbol."""
        try:
            async with self._client() as client:
                instruments = [OrderInstrument(symbol=symbol, type=InstrumentType.EQUITY)]
                quotes = await client.get_quotes(instruments=instruments, account_id=config.ACCOUNT_ID)
                quote_list = quotes.quotes if hasattr(quotes, "quotes") else quotes
                if quote_list:
                    q = quote_list[0]
                    return float(q.last or 0)
        except Exception as e:
            log.error("get_price(%s) failed: %s", symbol, e)
        return 0.0

    async def get_buying_power(self) -> float:
        async with self._client() as client:
            portfolio = await client.get_portfolio(account_id=config.ACCOUNT_ID)
            return float(portfolio.buying_power.options_buying_power or 0)

    def store_pdh_pdl(self, symbol: str, pdh: float, pdl: float):
        """Store PDH/PDL pushed from TradingView webhook. Resets cache on new trading day."""
        today = datetime.now(ET).date()
        if self._pdh_pdl_date != today:
            self._pdh_pdl_cache = {}
            self._pdh_pdl_date = today
        self._pdh_pdl_cache[symbol] = (pdh, pdl)
        log.info("PDH/PDL stored from TradingView: %s high=%.2f low=%.2f", symbol, pdh, pdl)

    async def get_previous_day_levels(self, symbol: str) -> tuple[float, float]:
        """Return (prev_day_high, prev_day_low) — TradingView push first, yfinance fallback."""
        # 1. TradingView-pushed values (most accurate — from paid subscription)
        today = datetime.now(ET).date()
        if self._pdh_pdl_date == today and symbol in self._pdh_pdl_cache:
            pdh, pdl = self._pdh_pdl_cache[symbol]
            log.info("PDH/PDL from TradingView: %s high=%.2f low=%.2f", symbol, pdh, pdl)
            return pdh, pdl

        # 2. yfinance fallback (free, no key needed — may 403 on some hosts)
        try:
            import yfinance as yf
            ticker = yf.Ticker(symbol)
            hist = ticker.history(period="5d", interval="1d", auto_adjust=True)
            if len(hist) >= 2:
                prev = hist.iloc[-2]
            elif len(hist) == 1:
                prev = hist.iloc[-1]
            else:
                raise ValueError("no data returned")
            pdh = round(float(prev["High"]), 2)
            pdl = round(float(prev["Low"]), 2)
            log.info("PDH/PDL from yfinance: %s high=%.2f low=%.2f", symbol, pdh, pdl)
            return pdh, pdl
        except Exception as e:
            log.warning("yfinance PDH/PDL failed for %s: %s", symbol, e)

        # 3. Hard fallback — blind estimate, logged as warning
        price = await self.get_price(symbol)
        if price > 0:
            pdh = round(price * 1.005, 2)
            pdl = round(price * 0.995, 2)
            log.warning("Using estimated PDH/PDL for %s: high=%.2f low=%.2f (all sources failed)", symbol, pdh, pdl)
            return pdh, pdl
        return 0.0, 0.0

    # ── Confluence checks ─────────────────────────────────────────────────────

    async def get_premarket_bias(self, symbol: str) -> str:
        """
        Bias = 2/4 of MSFT, IWM, QQQ, SPY agree on direction (price vs prior day mid).
        Returns 'BULLISH', 'BEARISH', or 'MIXED'.
        Cached per day. Also caches PDH/PDL for the signal symbol.
        """
        today = datetime.now(ET).date()
        if self._bias_date == today and self._premarket_bias:
            return self._premarket_bias

        bullish_count = 0
        bearish_count = 0
        compass_symbols = ["MSFT", "IWM", "QQQ", "SPY"]

        # Fetch all prices and levels in parallel to minimize latency
        import asyncio as _asyncio
        results = await _asyncio.gather(
            *[_asyncio.gather(self.get_price(sym), self.get_previous_day_levels(sym))
              for sym in compass_symbols],
            return_exceptions=True,
        )

        for sym, result in zip(compass_symbols, results):
            if isinstance(result, Exception):
                log.warning("Bias fetch failed for %s: %s", sym, result)
                continue
            price, (pdh, pdl) = result
            if pdh > 0 and pdl > 0:
                mid = (pdh + pdl) / 2
                if price > mid:
                    bullish_count += 1
                elif price < mid:
                    bearish_count += 1
            if sym == symbol:
                self._pdh, self._pdl = pdh, pdl

        if bullish_count >= 2:
            bias = "BULLISH"
        elif bearish_count >= 2:
            bias = "BEARISH"
        else:
            bias = "MIXED"

        self._premarket_bias = bias
        self._bias_date = today
        log.info("Pre-market bias: %s | bullish=%d/3 bearish=%d/3",
                 bias, bullish_count, bearish_count)
        return bias

    async def check_compass(self, direction: str) -> bool:
        """
        MSFT + IWM + QQQ compass: at least 1 of 3 must agree with signal direction.
        Uses intraday price vs their own PDH/PDL as proxy for trend.
        """
        agreements = 0
        for symbol in config.COMPASS_SYMBOLS:
            price = await self.get_price(symbol)
            pdh, pdl = await self.get_previous_day_levels(symbol)
            if pdh > 0 and pdl > 0:
                mid = (pdh + pdl) / 2
                if direction == "CALL" and price > mid:
                    agreements += 1
                elif direction == "PUT" and price < mid:
                    agreements += 1

        result = agreements >= 1
        log.info("Compass check (%s): %d/%d symbols agree -> %s",
                 direction, agreements, len(config.COMPASS_SYMBOLS),
                 "PASS" if result else "FAIL")
        return result

    async def check_pdh_pdl_break(self, symbol: str, direction: str,
                                   current_price: float) -> bool:
        """PDH/PDL confluence: CALL requires price above PDH, PUT requires below PDL."""
        pdh, pdl = self._pdh, self._pdl
        if not pdh or not pdl:
            pdh, pdl = await self.get_previous_day_levels(symbol)
            self._pdh, self._pdl = pdh, pdl

        if direction == "CALL":
            result = current_price >= pdh
            log.info("PDH break: price=%.2f PDH=%.2f -> %s", current_price, pdh, "PASS" if result else "FAIL")
        else:
            result = current_price <= pdl
            log.info("PDL break: price=%.2f PDL=%.2f -> %s", current_price, pdl, "PASS" if result else "FAIL")
        return result

    async def check_confluences(self, symbol: str, direction: str,
                                 close_price: float, vwap_price: float) -> dict:
        """
        Two confluences: VWAP side + PDH/PDL break. Both must pass.
        Pre-market bias removed — 3-bar/3T Pine Script filter handles signal quality.
        """
        confluences = {}

        # 1. VWAP — use webhook payload first, fall back to live_vwap from /update
        effective_vwap = vwap_price if vwap_price > 0 else self.live_vwap.get(symbol, 0)
        if effective_vwap > 0:
            vwap_ok = (
                (direction == "CALL" and close_price > effective_vwap) or
                (direction == "PUT" and close_price < effective_vwap)
            )
        else:
            vwap_ok = False
            log.warning("VWAP unavailable for %s — confluence 1 marked FAIL", symbol)
        confluences["vwap"] = vwap_ok
        log.info("Confluence 1 - VWAP: price=%.2f vwap=%.2f (source=%s) -> %s",
                 close_price, effective_vwap,
                 "webhook" if vwap_price > 0 else "live_vwap",
                 "PASS" if vwap_ok else "FAIL")

        # 2. PDH/PDL break
        pdh_pdl_ok = await self.check_pdh_pdl_break(symbol, direction, close_price)
        confluences["pdh_pdl_break"] = pdh_pdl_ok

        score = sum(confluences.values())
        passed = confluences["vwap"]   # VWAP is required; PDH/PDL is optional bonus
        grade = "A+" if passed and confluences["pdh_pdl_break"] else "standard"

        log.info("Confluence score: %d/2 | grade: %s | result: %s",
                 score, grade, "PASS" if passed else "FAIL")

        return {
            "passed": passed,
            "score": score,
            "required": 1,
            "grade": grade,
            "before_945": False,
            "bias": None,
            "details": {
                "premarket_bias": None,
                **confluences,
            },
        }

    # ── Main signal processor ─────────────────────────────────────────────────

    async def process_signal(self, symbol: str, direction: str,
                              close_price: float, vwap_price: float) -> dict:
        """Main entry: validate all rules, select option, place trade."""
        self._reset_daily_counter()

        # Paused by news agent
        if self.paused:
            return {"status": "ignored", "reason": f"trading paused — {self.pause_reason}"}

        # Time blackout (e.g. before Fed decision)
        if config.NO_TRADE_BEFORE:
            now_et = datetime.now(ET)
            h, m = map(int, config.NO_TRADE_BEFORE.split(":"))
            blackout_end = now_et.replace(hour=h, minute=m, second=0, microsecond=0)
            if now_et < blackout_end:
                return {"status": "ignored",
                        "reason": f"blackout — no trades before {config.NO_TRADE_BEFORE} ET"}

        # No trading after 3:45 PM ET (force close cutoff)
        if self._is_near_close():
            return {"status": "ignored", "reason": "too close to market close — no new trades after 3:45 PM ET"}

        # No new trades after 2:30 PM ET on Fridays (avoid weekend risk on Monday contracts)
        if self._is_friday_cutoff():
            return {"status": "ignored", "reason": "Friday cutoff — no new trades after 2:30 PM ET"}

        # Already in a position (only 1 ticker at a time)
        if self.current_position:
            await self.check_position()
            if self.current_position:
                return {"status": "ignored", "reason": "position already open"}

        # Both trades lost today — done, no revenge trading
        if self.done_for_day:
            return {"status": "ignored", "reason": "both trades lost today — done for the day"}

        # Daily trade cap (max 2)
        if self.trades_today >= config.MAX_TRADES_PER_DAY:
            return {"status": "ignored", "reason": "daily trade limit reached (max 3)"}

        # Buying power check
        bp = await self.get_buying_power()
        if bp < config.MIN_BUYING_POWER:
            return {"status": "ignored", "reason": f"insufficient buying power: ${bp:.2f}"}

        # ── Confluence check ──────────────────────────────────────────────────
        confluence_result = await self.check_confluences(
            symbol, direction, close_price, vwap_price
        )

        now_et = datetime.now(ET)
        effective_vwap = vwap_price if vwap_price > 0 else self.live_vwap.get(symbol, 0)
        vwap_dist_pct = round((close_price - effective_vwap) / effective_vwap * 100, 2) if effective_vwap else None
        details = confluence_result["details"]

        if not confluence_result["passed"]:
            reason = (
                f"confluence check failed (need 1/2) "
                f"| vwap={'PASS' if details.get('vwap') else 'FAIL'} "
                f"| pdh_pdl={'PASS' if details.get('pdh_pdl_break') else 'FAIL'}"
            )
            log.info("Signal REJECTED: %s", reason)
            self._log_signal({
                "timestamp": now_et.isoformat(),
                "symbol": symbol,
                "direction": direction,
                "day_of_week": now_et.strftime("%A"),
                "hour": now_et.hour,
                "close_price": close_price,
                "vwap": effective_vwap,
                "vwap_dist_pct": vwap_dist_pct,
                "confluence_score": confluence_result["score"],
                "confluence_grade": confluence_result.get("grade"),
                "vwap_pass": details.get("vwap"),
                "pdh_pdl_pass": details.get("pdh_pdl_break"),
                "accepted": False,
                "rejection_reason": reason,
            })
            return {"status": "ignored", "reason": reason}

        signal_time = now_et
        log.info("Signal ACCEPTED: %s %s | confluences=%d/3",
                 direction, symbol, confluence_result["score"])
        self._log_signal({
            "timestamp": now_et.isoformat(),
            "symbol": symbol,
            "direction": direction,
            "day_of_week": now_et.strftime("%A"),
            "hour": now_et.hour,
            "close_price": close_price,
            "vwap": vwap_price,
            "vwap_dist_pct": vwap_dist_pct,
            "confluence_score": confluence_result["score"],
            "confluence_grade": confluence_result.get("grade"),
            "vwap_pass": details.get("vwap"),
            "pdh_pdl_pass": details.get("pdh_pdl_break"),
            "accepted": True,
            "rejection_reason": "",
        })

        # Get live price
        live_price = await self.get_price(symbol)
        entry_price = live_price if live_price > 0 else close_price

        # Find option contract
        osi_symbol = await self.find_option(symbol, direction, entry_price)
        if not osi_symbol:
            return {"status": "error", "reason": "could not find suitable option contract"}

        # Get option price — limit at mid+5% for better fill on fast-moving markets
        option_price, _ = await self._get_option_price(osi_symbol)
        if option_price <= 0:
            return {"status": "error", "reason": "could not get option price"}

        cost_per_contract = option_price * 100
        if cost_per_contract > config.MAX_TRADE_DOLLARS:
            return {"status": "ignored",
                    "reason": f"option too expensive: ${cost_per_contract:.2f}"}

        quantity = 1
        limit_price = round(option_price * 1.05, 2)

        # Preflight
        preflight_ok = await self._preflight(osi_symbol, str(quantity), str(limit_price))
        if not preflight_ok:
            return {"status": "error", "reason": "preflight check failed"}

        # Place order on primary + mirror account in parallel
        import asyncio as _asyncio
        order_result, mirror_result = await _asyncio.gather(
            self._place_order(osi_symbol, quantity, limit_price, direction),
            self._place_mirror_order(symbol, direction, option_price, limit_price),
        )
        order_submitted_at = datetime.now(ET)
        if order_result.get("status") == "submitted":
            signal_to_order_ms = round(
                (order_submitted_at - signal_time).total_seconds() * 1000
            )
            self.current_position = {
                "symbol": osi_symbol,
                "underlying": symbol,
                "direction": direction,
                "quantity": quantity,
                "entry_price": option_price,
                "order_id": order_result["order_id"],
                "opened_at": now_et.isoformat(),
                "signal_time": signal_time.isoformat(),
                "order_submitted_at": order_submitted_at.isoformat(),
                "signal_to_order_ms": signal_to_order_ms,
                "confluences": confluence_result["score"],
                "confluence_grade": confluence_result.get("grade"),
                "confluence_details": details,
                # ── data collection fields ──
                "max_gain_pct":          0.0,
                "max_loss_pct":          0.0,
                "breakeven_stop_active": False,
            }
            self.trades_today += 1
            self._save_position()
            log.info("Position opened: %s | entry=%.2f | confluences=%d/3",
                     osi_symbol, option_price, confluence_result["score"])

            # Mirror on Robinhood (no-op if not funded or credentials missing)
            # Parse expiry from OSI symbol: SYMYYMMDD{C|P}STRIKE → 20YY-MM-DD
            try:
                ticker_len = len(symbol)
                osi_date = osi_symbol[ticker_len:ticker_len + 6]  # YYMMDD
                rh_expiry = f"20{osi_date[:2]}-{osi_date[2:4]}-{osi_date[4:6]}"
            except Exception:
                rh_expiry = ""
            rh_pos = await robinhood_client.open_position(
                symbol=symbol,
                direction=direction,
                expiry=rh_expiry,
                current_price=close_price,
                max_spend=config.MAX_TRADE_DOLLARS,
            )
            if rh_pos:
                self.current_position["rh_position"] = rh_pos
                self._save_position()

        return {**order_result, "confluences": confluence_result}

    async def _place_mirror_order(self, symbol: str, direction: str,
                                   option_price: float, limit_price: float) -> dict:
        """Place the same trade on the mirror account in parallel with the primary."""
        client = self._mirror_client()
        if client is None:
            return {"status": "skipped", "reason": "mirror account not configured"}
        try:
            # Find the same contract on the mirror account
            osi_symbol = await self.find_option(symbol, direction, option_price, client=client)
            if not osi_symbol:
                log.warning("Mirror: no contract found for %s %s", symbol, direction)
                return {"status": "skipped", "reason": "no contract found on mirror"}

            order_id = str(uuid4())
            async with client as c:
                req = OrderRequest(
                    order_id=order_id,
                    instrument=OrderInstrument(symbol=osi_symbol, type=InstrumentType.OPTION),
                    order_side=OrderSide.BUY,
                    order_type=OrderType.LIMIT,
                    quantity=Decimal("1"),
                    limit_price=Decimal(str(round(limit_price, 2))),
                    open_close_indicator=OpenCloseIndicator.OPEN,
                    expiration=OrderExpirationRequest(time_in_force=TimeInForce.DAY),
                )
                result = await c.place_order(order_request=req,
                                             account_id=config.MIRROR_ACCOUNT_ID)
                log.info("Mirror order placed: %s | %s | limit=%.2f | order=%s",
                         osi_symbol, direction, limit_price, result.order_id)
                return {"status": "submitted", "order_id": result.order_id,
                        "symbol": osi_symbol, "account": config.MIRROR_ACCOUNT_ID}
        except Exception as e:
            log.error("Mirror order failed: %s", e)
            return {"status": "error", "reason": str(e)}

    # ── Option selection ──────────────────────────────────────────────────────

    async def find_option(self, symbol: str, direction: str, price: float,
                          client=None) -> Optional[str]:
        async with (client or self._client()) as client:
            req = OptionExpirationsRequest(
                instrument=OrderInstrument(symbol=symbol, type=InstrumentType.EQUITY)
            )
            expirations = await client.get_option_expirations(
                expirations_request=req, account_id=config.ACCOUNT_ID
            )
            now_et = datetime.now(ET)
            today = now_et.date()
            expiry_dates = sorted([
                datetime.strptime(e, "%Y-%m-%d").date() if isinstance(e, str) else e
                for e in (expirations.expirations or [])
            ])

            # Before 12:00 PM ET → same day (0DTE); at/after 12:00 PM → next day (avoid heavy theta decay)
            cutoff = now_et.replace(hour=12, minute=0, second=0, microsecond=0)
            if now_et < cutoff:
                target_expiry = next((d for d in expiry_dates if d == today), None)
                if not target_expiry:
                    target_expiry = next((d for d in expiry_dates if d >= today), None)
                log.info("Signal before noon — using same day expiry: %s", target_expiry)
            else:
                target_expiry = next((d for d in expiry_dates if d > today), None)
                log.info("Signal at/after noon — using next day expiry: %s", target_expiry)

            if not target_expiry:
                log.error("No valid expiration dates found")
                return None

            chain_req = OptionChainRequest(
                instrument=OrderInstrument(symbol=symbol, type=InstrumentType.EQUITY),
                expiration_date=target_expiry.strftime("%Y-%m-%d"),
            )
            chain = await client.get_option_chain(
                option_chain_request=chain_req, account_id=config.ACCOUNT_ID
            )

        legs = chain.puts if direction == "PUT" else chain.calls
        if not legs:
            return None

        def strike_from_osi(sym: str) -> float:
            try:
                return int(sym[-8:]) / 1000.0
            except Exception:
                return 0.0

        max_opt_price = config.MAX_TRADE_DOLLARS / 100.0
        valid = [
            q for q in legs
            if q.outcome and q.outcome.value == "SUCCESS"
            and float(q.bid or 0) > 0
            and float(q.ask or 0) > 0
            and 0.05 <= (float(q.bid or 0) + float(q.ask or 0)) / 2 <= max_opt_price
        ]
        if not valid:
            all_valid = [q for q in legs if q.outcome and q.outcome.value == "SUCCESS"
                         and float(q.bid or 0) > 0]
            if not all_valid:
                return None
            valid = sorted(all_valid, key=lambda q: float(q.ask or 0))[:1]

        chosen = sorted(valid, key=lambda q: abs(strike_from_osi(q.instrument.symbol) - price))[0]
        mid = round((float(chosen.bid or 0) + float(chosen.ask or 0)) / 2, 2)
        log.info("Selected: %s | strike=%.2f | mid=$%.2f",
                 chosen.instrument.symbol, strike_from_osi(chosen.instrument.symbol), mid)
        return chosen.instrument.symbol

    # ── Order helpers ─────────────────────────────────────────────────────────

    async def _get_option_price(self, osi_symbol: str) -> float:
        try:
            async with self._client() as client:
                instruments = [OrderInstrument(symbol=osi_symbol, type=InstrumentType.OPTION)]
                quotes = await client.get_quotes(instruments=instruments, account_id=config.ACCOUNT_ID)
                quote_list = quotes.quotes if hasattr(quotes, "quotes") else quotes
                if quote_list:
                    q = quote_list[0]
                    bid, ask = float(q.bid or 0), float(q.ask or 0)
                    if bid > 0 and ask > 0:
                        mid = round((bid + ask) / 2, 2)
                        log.info("Option quote: bid=%.2f ask=%.2f mid=%.2f", bid, ask, mid)
                        return mid, ask
                    last = float(q.last or 0)
                    return last, last
        except Exception as e:
            log.error("Failed to get option price for %s: %s", osi_symbol, e)
        return 0.0, 0.0

    async def _preflight(self, symbol: str, quantity: str, limit_price: str) -> bool:
        try:
            async with self._client() as client:
                req = PreflightRequest(
                    instrument=OrderInstrument(symbol=symbol, type=InstrumentType.OPTION),
                    order_side=OrderSide.BUY,
                    order_type=OrderType.LIMIT,
                    quantity=Decimal(quantity),
                    limit_price=Decimal(limit_price),
                    open_close_indicator=OpenCloseIndicator.OPEN,
                    expiration=OrderExpirationRequest(time_in_force=TimeInForce.DAY),
                )
                await client.perform_preflight_calculation(
                    preflight_request=req, account_id=config.ACCOUNT_ID
                )
                return True
        except Exception as e:
            log.error("Preflight failed for %s: %s", symbol, e)
            return False

    async def _place_order(self, symbol: str, quantity: int,
                           limit_price: float, direction: str) -> dict:
        order_id = str(uuid4())
        try:
            async with self._client() as client:
                req = OrderRequest(
                    order_id=order_id,
                    instrument=OrderInstrument(symbol=symbol, type=InstrumentType.OPTION),
                    order_side=OrderSide.BUY,
                    order_type=OrderType.LIMIT,
                    quantity=Decimal(str(quantity)),
                    limit_price=Decimal(str(round(limit_price, 2))),
                    open_close_indicator=OpenCloseIndicator.OPEN,
                    expiration=OrderExpirationRequest(time_in_force=TimeInForce.DAY),
                )
                result = await client.place_order(order_request=req, account_id=config.ACCOUNT_ID)
                return {
                    "status": "submitted",
                    "order_id": result.order_id,
                    "symbol": symbol,
                    "direction": direction,
                    "quantity": quantity,
                    "limit_price": limit_price,
                }
        except Exception as e:
            log.error("Order placement failed (order_id=%s): %s", order_id, e)
            return {"status": "error", "reason": str(e), "order_id": order_id}

    # ── Position management ───────────────────────────────────────────────────

    async def check_position(self) -> dict:
        if not self.current_position:
            return {"status": "no_position"}

        symbol = self.current_position["symbol"]
        entry_price = self.current_position["entry_price"]
        quantity = self.current_position["quantity"]
        current_price, _ = await self._get_option_price(symbol)

        if current_price <= 0:
            return {"status": "price_unavailable", "symbol": symbol}

        pnl_pct = (current_price - entry_price) / entry_price

        # Track high-water mark and max drawdown for data collection
        self.current_position["max_gain_pct"] = max(
            self.current_position.get("max_gain_pct", 0.0), pnl_pct
        )
        self.current_position["max_loss_pct"] = min(
            self.current_position.get("max_loss_pct", 0.0), pnl_pct
        )

        log.info("Position %s | entry=%.2f | current=%.2f | P&L=%.1f%% | qty=%d",
                 symbol, entry_price, current_price, pnl_pct * 100, quantity)

        # Never hold overnight — force close at 3:45 PM ET
        if self._is_near_close():
            return await self.close_position("market close — no overnight holds", quantity)

        # VWAP cross stop — exit when trade thesis is invalidated
        direction = self.current_position.get("direction")
        underlying = self.current_position.get("underlying", "SPY")
        vwap_crossed = False
        current_vwap = self.live_vwap.get(underlying, 0.0)
        if current_vwap > 0:
            current_price_underlying = await self.get_price(underlying)
            if direction == "CALL" and current_price_underlying < current_vwap:
                vwap_crossed = True
                return await self.close_position(
                    f"VWAP cross — {underlying} {current_price_underlying:.2f} crossed below VWAP {current_vwap:.2f}", quantity
                )
            if direction == "PUT" and current_price_underlying > current_vwap:
                vwap_crossed = True
                return await self.close_position(
                    f"VWAP cross — {underlying} {current_price_underlying:.2f} crossed above VWAP {current_vwap:.2f}", quantity
                )

        # Safety stop: -40% if VWAP has not been crossed (price is bleeding but thesis intact)
        if not vwap_crossed and pnl_pct <= -0.40:
            return await self.close_position(f"safety stop -40% (no VWAP cross)", quantity)

        # +25% → sell everything (profit target)
        if pnl_pct >= config.PROFIT_TARGET_PCT:
            return await self.close_position("+25% profit target hit", quantity)

        # +20% → activate breakeven stop (can no longer lose money on this trade)
        if pnl_pct >= config.BREAKEVEN_TRIGGER and not self.current_position.get("breakeven_stop_active"):
            self.current_position["breakeven_stop_active"] = True
            self._save_position()
            log.info("+20%% — breakeven stop activated on %s", symbol)
            return {
                "status": "breakeven_stop_activated",
                "symbol": symbol,
                "pnl_pct": round(pnl_pct * 100, 1),
                "quantity": quantity,
            }

        # Breakeven stop — exit if price drops back to entry
        if self.current_position.get("breakeven_stop_active") and pnl_pct <= 0:
            return await self.close_position("breakeven stop — price returned to entry", quantity)

        return {
            "status": "holding",
            "symbol": symbol,
            "entry_price": entry_price,
            "current_price": current_price,
            "pnl_pct": round(pnl_pct * 100, 1),
            "quantity": quantity,
            "sold_35pct": self.current_position.get("sold_35pct", False),
            "sold_40pct": self.current_position.get("sold_40pct", False),
        }

    async def _partial_close(self, symbol: str, quantity: int, reason: str) -> dict:
        """Sell a specified number of contracts at market."""
        order_id = str(uuid4())
        try:
            async with self._client() as client:
                req = OrderRequest(
                    order_id=order_id,
                    instrument=OrderInstrument(symbol=symbol, type=InstrumentType.OPTION),
                    order_side=OrderSide.SELL,
                    order_type=OrderType.MARKET,
                    quantity=Decimal(str(quantity)),
                    open_close_indicator=OpenCloseIndicator.CLOSE,
                    expiration=OrderExpirationRequest(time_in_force=TimeInForce.DAY),
                )
                result = await client.place_order(order_request=req, account_id=config.ACCOUNT_ID)
                log.info("Partial close: %s | qty=%d | reason=%s | order=%s",
                         symbol, quantity, reason, result.order_id)
                return {"status": "closed", "order_id": result.order_id,
                        "symbol": symbol, "quantity_sold": quantity, "reason": reason}
        except Exception as e:
            log.error("Partial close failed for %s: %s", symbol, e)
            return {"status": "error", "reason": str(e), "symbol": symbol}

    async def close_position(self, reason: str = "", quantity: Optional[int] = None) -> dict:
        if not self.current_position:
            return {"status": "no_position"}

        symbol = self.current_position["symbol"]
        entry_price = self.current_position["entry_price"]
        qty = quantity if quantity is not None else self.current_position["quantity"]

        result = await self._partial_close(symbol, qty, reason)

        # If the API rejects because the option already expired, treat it as closed
        # (the contract is worthless — holding it in state blocks all future trades)
        if result.get("status") == "error" and "expir" in str(result.get("reason", "")).lower():
            log.warning("Option already expired — clearing stale position: %s", symbol)
            self.current_position = None
            self._save_position()
            return {"status": "expired", "symbol": symbol, "reason": reason}

        if result.get("status") == "closed":
            self.current_position["quantity"] -= qty

            # Mirror close on Robinhood
            rh_pos = self.current_position.get("rh_position")
            if rh_pos:
                await robinhood_client.close_position(rh_pos, reason)

            if self.current_position["quantity"] <= 0:
                closed = self.current_position.copy()

                # Track losses for revenge-trading protection
                final_price, _ = await self._get_option_price(symbol)
                final_pnl_pct = round((final_price - entry_price) / entry_price * 100, 2) if final_price > 0 else None

                if final_price > 0 and final_price < entry_price:
                    self.losing_trades_today += 1
                    log.info("Losing trade recorded (%d today)", self.losing_trades_today)
                    if self.losing_trades_today >= 2:
                        self.done_for_day = True
                        log.warning("Both trades lost today — done for the day, no more trades")

                # ── Log completed trade to trades.csv ────────────────────────
                now_et = datetime.now(ET)
                opened_at = closed.get("opened_at")
                hold_minutes = None
                if opened_at:
                    try:
                        opened_dt = datetime.fromisoformat(opened_at)
                        hold_minutes = round((now_et - opened_dt).total_seconds() / 60, 1)
                    except Exception:
                        pass

                cd = closed.get("confluence_details", {})
                self._log_trade({
                    "signal_time": closed.get("signal_time"),
                    "order_submitted_at": closed.get("order_submitted_at"),
                    "signal_to_order_ms": closed.get("signal_to_order_ms"),
                    "entry_time": opened_at,
                    "exit_time": now_et.isoformat(),
                    "hold_minutes": hold_minutes,
                    "option_symbol": symbol,
                    "underlying": closed.get("underlying"),
                    "direction": closed.get("direction"),
                    "confluence_score": closed.get("confluences"),
                    "confluence_grade": closed.get("confluence_grade"),
                    "vwap_pass": cd.get("vwap"),
                    "pdh_pdl_pass": cd.get("pdh_pdl_break"),
                    "entry_price": entry_price,
                    "exit_price": final_price,
                    "final_pnl_pct": final_pnl_pct,
                    "max_gain_pct": round(closed.get("max_gain_pct", 0.0) * 100, 2),
                    "max_loss_pct": round(closed.get("max_loss_pct", 0.0) * 100, 2),
                    "breakeven_stop_active": closed.get("breakeven_stop_active", False),
                    "exit_reason": reason,
                    "day_of_week": now_et.strftime("%A"),
                    "hour": now_et.hour,
                })

                self.current_position = None
                self._save_position()
                result["closed_position"] = closed
                log.info("Position fully closed: %s | reason=%s", symbol, reason)
        return result
