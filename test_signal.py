"""
Test script — sends a mock PUT signal and shows what the agent would do.
Bypasses market hours check for testing purposes.
"""

import asyncio
import sys
import os

# Add parent dir to path
sys.path.insert(0, os.path.dirname(__file__))

import config
from trader import StratTrader


async def test():
    print("=" * 55)
    print("SPY AGENT — DRY RUN TEST")
    print("=" * 55)

    trader = StratTrader()

    # Step 1: Check buying power
    print("\n[1] Checking buying power...")
    bp = await trader.get_buying_power()
    print(f"    Options buying power: ${bp:.2f}")

    # Step 2: Get live SPY price
    print("\n[2] Fetching live SPY price...")
    price = await trader.get_spy_price()
    print(f"    SPY last price: ${price:.2f}")

    # Step 3: Find a PUT option (simulating a 3-bar PUT signal)
    print("\n[3] Finding ATM+1 PUT option (1-strike OTM)...")
    osi = await trader.find_option("PUT", price)
    if osi:
        print(f"    Selected contract: {osi}")
    else:
        print("    ERROR: No option found — market may be closed, no 0DTE available")
        return

    # Step 4: Get its price
    print("\n[4] Getting option price...")
    opt_price = await trader._get_option_price(osi)
    cost = opt_price * 100
    print(f"    Mid price: ${opt_price:.2f} | Cost for 1 contract: ${cost:.2f}")

    if cost > config.MAX_TRADE_DOLLARS:
        print(f"    >> Too expensive (max ${config.MAX_TRADE_DOLLARS}) -- would SKIP this trade")
    else:
        print(f"    OK Within budget (max ${config.MAX_TRADE_DOLLARS})")

    # Step 5: Preflight (no order placed)
    print("\n[5] Running preflight check (no order placed)...")
    limit = round(opt_price * 1.02, 2)
    ok = await trader._preflight(osi, "1", str(limit))
    print(f"    Preflight: {'PASSED' if ok else 'FAILED'}")

    print("\n" + "=" * 55)
    print("DRY RUN COMPLETE — no order was placed")
    print(f"If this were a live PUT signal during market hours:")
    if cost <= config.MAX_TRADE_DOLLARS and ok:
        print(f"  >> Would BUY 1x {osi}")
        print(f"  >> Limit price: ${limit:.2f} | Total cost: ~${cost:.2f}")
        print(f"  >> Profit target: ${opt_price * 1.5:.2f} (+50%)")
        print(f"  >> Stop loss:    $0.00 (full loss)")
    else:
        print("  → Would SKIP (too expensive or preflight failed)")
    print("=" * 55)


if __name__ == "__main__":
    asyncio.run(test())
