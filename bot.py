#!/usr/bin/env python3
"""
Paper bot (virtual trades only, no exchange keys).
Idea: sideways range on BTC 15m, breakout confirmed by high volume ("VOL"),
enter in the breakout direction, stop = opposite side of the range or 1.5 x ATR
(whichever is closer), take profit = 2R. One trade at a time.
Runs once per call (GitHub Actions cron), keeps state in state.json, journal in trades.csv.
This approximates the Vela indicator; tune the CONFIG values below.
Not financial advice.
"""
import csv
import json
import os
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone

# ---------------- CONFIG ----------------
SYMBOL = "BTCUSDT"
TF_MIN = 15
TF_MS = TF_MIN * 60 * 1000
RANGE_MIN_LEN = 10      # minimum candles in a sideways range
RANGE_MAX_LEN = 200     # drop a range that lasts longer
RANGE_ATR_MULT = 3.0    # max range height, in ATR(14)
ATR_LEN = 14
