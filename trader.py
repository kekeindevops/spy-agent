"""
Core trading logic: option selection, order placement, position management.
"""

import asyncio
import logging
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

log = logging.getLogger(__name__)
ET = pytz.timezone("America/New_York")


class StratTrader:
    def __init__(self):
        self.current_position: Optional[dict] = None  # {symbol, side, quantity, entry_price, order_id}
        self.trades_today: int = 0
        self.last_trade_date: Optional[date] = None

    def _client(self) -> AsyncPublicApiClient:
        return AsyncPublicApiClient(
            auth_config=ApiKeyAuthConfig(api_secret_key=config.PUBLIC_COM_SECRET),
            config=AsyncPublicApiClientConfiguration(
                default_account_number=config.ACCOUNT_ID,
            ),
        )

    def _reset_daily_counter(self):
        today = datetime.now(ET).date()
        if self.last_trade_date != today:
            self.trades_today = 0
            self.last_trade_date = today

    async def get_buying_power(self) -> float:
        async with self._client() as client:
            portfolio = await client.get_portfolio(account_id=config.ACCOUNT_ID)
            return float(portfolio.buying_power.options_buying_power or 0)

    async def get_spy_price(self) -> float:
        async with self._client() as client:
            instruments = [OrderInstrument(symbol=config.SYMBOL, type=InstrumentType.EQUITY)]
            quotes = await client.get_quotes(instruments=instruments, account_id=config.ACCOUNT_ID)
            quote_list = quotes.quotes if hasattr(quotes, "quotes") else quotes
            if quote_list:
                q = quote_list[0]
                return float(q.last or 0)
        return 0.0

    async def find_option(self, direction: str, spy_price: float) -> Optional[str]:
        """
        Find an appropriate SPY option contract.
        Returns the OSI symbol (e.g. 'SPY260606P00737000') or None.
        """
        async with self._client() as client:
            # Get expirations
            req = OptionExpirationsRequest(
                instrument=OrderInstrument(symbol=config.SYMBOL, type=InstrumentType.EQUITY)
            )
            expirations = await client.get_option_expirations(
                expirations_request=req, account_id=config.ACCOUNT_ID
            )

            today = datetime.now(ET).date()
            expiry_dates = sorted([
                datetime.strptime(e, "%Y-%m-%d").date() if isinstance(e, str) else e
                for e in (expirations.expirations or [])
            ])

            # Pick expiry: prefer same day, fallback to next available
            target_expiry = None
            for d in expiry_dates:
                if d >= today:
                    target_expiry = d
                    break

            if not target_expiry:
                log.error("No valid expiration dates found")
                return None

            log.info("Using expiry: %s", target_expiry)

            # Get option chain for that expiry
            chain_req = OptionChainRequest(
                instrument=OrderInstrument(symbol=config.SYMBOL, type=InstrumentType.EQUITY),
                expiration_date=target_expiry.strftime("%Y-%m-%d"),
            )
            chain = await client.get_option_chain(
                option_chain_request=chain_req, account_id=config.ACCOUNT_ID
            )

        # chain.calls / chain.puts are lists of Quote objects
        # OSI symbol format: SPY260609P00735000 — strike = last 8 digits / 1000
        legs = chain.puts if direction == "PUT" else chain.calls
        if not legs:
            log.error("No %s options found in chain", direction)
            return None

        def strike_from_osi(symbol: str) -> float:
            try:
                return int(symbol[-8:]) / 1000.0
            except Exception:
                return 0.0

        # Filter: only options with valid quotes and price within budget
        max_option_price = config.MAX_TRADE_DOLLARS / 100.0  # e.g. $80 budget = $0.80 max premium
        min_option_price = 0.05  # don't buy lottery tickets under 5 cents

        valid = [
            q for q in legs
            if q.outcome and q.outcome.value == "SUCCESS"
            and float(q.bid or 0) > 0
            and float(q.ask or 0) > 0
            and min_option_price <= (float(q.bid or 0) + float(q.ask or 0)) / 2 <= max_option_price
        ]

        if not valid:
            log.warning("No %s options in price range $%.2f-$%.2f — checking ATM anyway",
                        direction, min_option_price, max_option_price)
            # Fallback: pick cheapest valid option
            all_valid = [q for q in legs if q.outcome and q.outcome.value == "SUCCESS"
                         and float(q.bid or 0) > 0]
            if not all_valid:
                log.error("No valid %s options at all", direction)
                return None
            valid = sorted(all_valid, key=lambda q: float(q.ask or 0))[:1]

        # Among affordable options, pick the one closest to ATM (highest delta)
        chosen = sorted(valid, key=lambda q: abs(strike_from_osi(q.instrument.symbol) - spy_price))[0]
        strike = strike_from_osi(chosen.instrument.symbol)
        mid = round((float(chosen.bid or 0) + float(chosen.ask or 0)) / 2, 2)

        log.info("Selected option: %s | strike=%.2f | mid=$%.2f",
                 chosen.instrument.symbol, strike, mid)

        return chosen.instrument.symbol

    async def process_signal(self, direction: str, close_price: float) -> dict:
        """Main entry: validate risk rules, select option, place trade."""
        self._reset_daily_counter()

        # Already in a position
        if self.current_position:
            log.info("Already in position %s — checking P&L before new signal",
                     self.current_position["symbol"])
            await self.check_position()
            if self.current_position:
                return {"status": "ignored", "reason": "position already open"}

        # Daily trade cap
        if self.trades_today >= config.MAX_TRADES_PER_DAY:
            log.info("Daily trade limit (%d) reached", config.MAX_TRADES_PER_DAY)
            return {"status": "ignored", "reason": "daily trade limit reached"}

        # Buying power check
        bp = await self.get_buying_power()
        if bp < config.MIN_BUYING_POWER:
            log.warning("Buying power $%.2f below minimum $%.2f", bp, config.MIN_BUYING_POWER)
            return {"status": "ignored", "reason": f"insufficient buying power: ${bp:.2f}"}

        # Get live SPY price (use close from signal, confirm live)
        live_price = await self.get_spy_price()
        spy_price = live_price if live_price > 0 else close_price
        log.info("SPY price: %.2f (live) / %.2f (signal)", live_price, close_price)

        # Find option contract
        osi_symbol = await self.find_option(direction, spy_price)
        if not osi_symbol:
            return {"status": "error", "reason": "could not find suitable option contract"}

        # Get option price for sizing
        option_price = await self._get_option_price(osi_symbol)
        if option_price <= 0:
            return {"status": "error", "reason": "could not get option price"}

        # Size: how many contracts can we afford? Max 1 contract for small account
        cost_per_contract = option_price * 100  # 1 contract = 100 shares
        if cost_per_contract > config.MAX_TRADE_DOLLARS:
            log.info("Option cost $%.2f exceeds max $%.2f — skipping",
                     cost_per_contract, config.MAX_TRADE_DOLLARS)
            return {"status": "ignored",
                    "reason": f"option too expensive: ${cost_per_contract:.2f} per contract"}

        quantity = 1  # Always 1 contract on small account
        limit_price = round(option_price * 1.02, 2)  # Pay up to 2% above mark to get filled

        # Preflight check
        preflight_ok = await self._preflight(osi_symbol, str(quantity), str(limit_price))
        if not preflight_ok:
            return {"status": "error", "reason": "preflight check failed"}

        # Place the order
        order_result = await self._place_order(osi_symbol, quantity, limit_price, direction)
        if order_result.get("status") == "submitted":
            self.current_position = {
                "symbol": osi_symbol,
                "direction": direction,
                "quantity": quantity,
                "entry_price": option_price,
                "order_id": order_result["order_id"],
                "opened_at": datetime.now(ET).isoformat(),
            }
            self.trades_today += 1
            log.info("Position opened: %s | entry=%.2f | order_id=%s",
                     osi_symbol, option_price, order_result["order_id"])

        return order_result

    async def _get_option_price(self, osi_symbol: str) -> float:
        """Get the mid-price of an option."""
        try:
            async with self._client() as client:
                instruments = [OrderInstrument(symbol=osi_symbol, type=InstrumentType.OPTION)]
                quotes = await client.get_quotes(
                    instruments=instruments, account_id=config.ACCOUNT_ID
                )
                quote_list = quotes.quotes if hasattr(quotes, "quotes") else quotes
                if quote_list:
                    q = quote_list[0]
                    bid = float(q.bid or 0)
                    ask = float(q.ask or 0)
                    if bid > 0 and ask > 0:
                        return round((bid + ask) / 2, 2)
                    return float(q.last or 0)
        except Exception as e:
            log.error("Failed to get option price for %s: %s", osi_symbol, e)
        return 0.0

    async def _preflight(self, symbol: str, quantity: str, limit_price: str) -> bool:
        """Run preflight check. Returns True if order looks valid."""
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
                result = await client.perform_preflight_calculation(
                    preflight_request=req, account_id=config.ACCOUNT_ID
                )
                log.info("Preflight OK: %s", result)
                return True
        except Exception as e:
            log.error("Preflight failed for %s: %s", symbol, e)
            return False

    async def _place_order(self, symbol: str, quantity: int,
                           limit_price: float, direction: str) -> dict:
        """Place a limit buy order for the option."""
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
                result = await client.place_order(
                    order_request=req, account_id=config.ACCOUNT_ID
                )
                log.info("Order placed: %s | symbol=%s | qty=%d | limit=%.2f",
                         result.order_id, symbol, quantity, limit_price)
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

    async def check_position(self) -> dict:
        """Check current position P&L and close if profit/stop targets hit."""
        if not self.current_position:
            return {"status": "no_position"}

        symbol = self.current_position["symbol"]
        entry_price = self.current_position["entry_price"]

        current_price = await self._get_option_price(symbol)
        if current_price <= 0:
            log.warning("Could not get current price for %s", symbol)
            return {"status": "price_unavailable", "symbol": symbol}

        pnl_pct = (current_price - entry_price) / entry_price
        log.info("Position %s | entry=%.2f | current=%.2f | P&L=%.1f%%",
                 symbol, entry_price, current_price, pnl_pct * 100)

        # Check exit conditions
        if pnl_pct >= config.PROFIT_TARGET_PCT:
            log.info("Profit target hit (%.1f%%) — closing position", pnl_pct * 100)
            return await self.close_position(f"profit target {pnl_pct*100:.1f}%")

        if pnl_pct <= -config.STOP_LOSS_PCT:
            log.info("Stop loss hit (%.1f%%) — closing position", pnl_pct * 100)
            return await self.close_position(f"stop loss {pnl_pct*100:.1f}%")

        return {
            "status": "holding",
            "symbol": symbol,
            "entry_price": entry_price,
            "current_price": current_price,
            "pnl_pct": round(pnl_pct * 100, 1),
        }

    async def close_position(self, reason: str = "") -> dict:
        """Place a market sell order to close the current position."""
        if not self.current_position:
            return {"status": "no_position"}

        symbol = self.current_position["symbol"]
        quantity = self.current_position["quantity"]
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
                result = await client.place_order(
                    order_request=req, account_id=config.ACCOUNT_ID
                )
                log.info("Close order placed: %s | reason=%s | symbol=%s",
                         result.order_id, reason, symbol)
                closed = self.current_position.copy()
                self.current_position = None
                return {
                    "status": "closed",
                    "reason": reason,
                    "order_id": result.order_id,
                    "symbol": symbol,
                    "closed_position": closed,
                }
        except Exception as e:
            log.error("Failed to close position %s: %s", symbol, e)
            return {"status": "error", "reason": str(e), "symbol": symbol}
