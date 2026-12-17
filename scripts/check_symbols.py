#!/usr/bin/env python3
"""Check which ALPHA3_ASSETS exist on the configured Binance API base."""
import os, requests
os.environ.setdefault("BINANCE_DEMO_LIVE", "false")
os.environ.setdefault("BINANCE_USE_TESTNET", "false")
from binance_config import BINANCE_API_BASE, ALPHA3_ASSETS

print(f"API base: {BINANCE_API_BASE}")
r = requests.get(f"{BINANCE_API_BASE}/exchangeInfo", timeout=10)
data = r.json()
symbols = {s["symbol"] for s in data.get("symbols", [])}
valid = [a for a in ALPHA3_ASSETS if a in symbols]
invalid = [a for a in ALPHA3_ASSETS if a not in symbols]
print(f"Valid  ({len(valid)}/48): {', '.join(valid)}")
print(f"Invalid({len(invalid)}/48): {', '.join(invalid)}")
