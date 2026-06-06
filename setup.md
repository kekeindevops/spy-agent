# SPY Strat Agent — Setup Guide

## 1. Install dependencies

```
pip install flask publicdotcom-py pytz requests
```

## 2. Expose the server to the internet (for TradingView webhooks)

TradingView needs a public URL to send alerts to. Use ngrok (free):

```
# Install ngrok from https://ngrok.com/download
ngrok http 5000
```

Copy the https URL it gives you, e.g.: `https://abc123.ngrok.io`

## 3. Start the agent

```
python main.py
```

In a second terminal:
```
python monitor.py
```

## 4. Set up TradingView alerts

For each indicator you want to fire signals from:

### Strat Assistant alert:
1. Click the Strat Assistant indicator on your chart
2. Right-click → "Add Alert"
3. Condition: set to fire on CALL or PUT label appearance
4. Alert Message (paste exactly):
   ```
   {"signal":"{{plot("CALL/PUT")}}","close":"{{close}}","vwap":"{{plot("VWAP")}}","bar_type":"{{plot("Bar Type")}}","time":"{{timenow}}"}
   ```
   **Note:** You need to check the exact output variable names in Strat Assistant's Pine Script.
   The safest approach: create TWO alerts — one for CALL signals, one for PUT signals,
   with hardcoded signal values:
   
   CALL alert message:
   ```
   {"signal":"CALL","close":"{{close}}","vwap":"{{plot("VWAP")}}","bar_type":"3","time":"{{timenow}}"}
   ```
   PUT alert message:
   ```
   {"signal":"PUT","close":"{{close}}","vwap":"{{plot("VWAP")}}","bar_type":"3","time":"{{timenow}}"}
   ```
5. Webhook URL: `https://abc123.ngrok.io/webhook`
6. Check "Send webhook notification"

## 5. Test it

Send a test signal manually:
```
curl -X POST http://localhost:5000/webhook \
  -H "Content-Type: application/json" \
  -d '{"signal":"PUT","close":"737.00","vwap":"740.00","bar_type":"3"}'
```

Check status:
```
curl http://localhost:5000/status
```

## Risk settings (edit config.py)

| Setting | Default | Description |
|---------|---------|-------------|
| `MAX_TRADE_DOLLARS` | $150 | Max cost per trade |
| `MIN_BUYING_POWER` | $60 | Don't trade below this |
| `PROFIT_TARGET_PCT` | 50% | Auto-close at 50% gain |
| `STOP_LOSS_PCT` | 100% | Auto-close at 100% loss |
| `MAX_TRADES_PER_DAY` | 3 | Daily trade cap |
| `VALID_BAR_TYPES` | 3, 3T | Only trade these Strat setups |

## Important notes

- Account needs **at least $60–$200** in buying power (currently $41.53 — fund before trading)
- SPY options typically cost $50–$300 per contract
- This is a CASH account — no margin, trades settle T+1
- Level 2 options = you can buy calls and puts only (no naked selling)
- Always paper trade / test with 1 contract first
