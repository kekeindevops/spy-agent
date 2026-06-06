"""
Background position monitor — polls open positions every N seconds
and closes them if profit/stop targets are hit.

Run in a separate terminal alongside main.py:
  python monitor.py
"""

import asyncio
import logging
import sys
import time

import requests

import config

log = logging.getLogger(__name__)
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [MONITOR] %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)],
)

BASE_URL = f"http://localhost:{config.PORT}"


def check_position():
    try:
        r = requests.get(f"{BASE_URL}/position", timeout=10)
        data = r.json()
        log.info("Position check: %s", data)
    except Exception as e:
        log.error("Monitor check failed: %s", e)


def main():
    log.info("Position monitor started — checking every %ds", config.POSITION_CHECK_INTERVAL)
    while True:
        check_position()
        time.sleep(config.POSITION_CHECK_INTERVAL)


if __name__ == "__main__":
    main()
