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
VOL_LOOKBACK = 20       # average volume of previous N candles
VOL_MULT = 2.0          # breakout volume must be >= VOL_MULT x average
STOP_ATR_MULT = 1.5
RR = 2.0                # take profit = RR x risk
RISK_PCT = 1.0          # % of virtual equity risked per trade
START_EQUITY = 10000.0  # virtual dollars
FEE_PCT = 0.1           # per side
SLIP_PCT = 0.02         # per side, adverse
MAX_LEVERAGE = 3.0
HEARTBEAT_HOUR_UTC = 6  # daily "bot is alive" message
STATE_FILE = "state.json"
TRADES_FILE = "trades.csv"
TRADES_HEADER = ["close_time_utc", "open_time_utc", "side", "entry", "exit",
                 "reason", "qty", "pnl_usd", "r_multiple", "equity_after"]


# ---------------- helpers ----------------
def utc(ms):
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).strftime("%Y-%m-%d %H:%M")


def http_get(url, timeout=20):
    req = urllib.request.Request(url, headers={"User-Agent": "paper-bot/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode())


def make_notifier():
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    chat = os.environ.get("TELEGRAM_CHAT_ID")

    def notify(text):
        print(text)
        if not token or not chat:
            return
        try:
            data = urllib.parse.urlencode({"chat_id": chat, "text": text}).encode()
            req = urllib.request.Request(
                f"https://api.telegram.org/bot{token}/sendMessage", data=data)
            urllib.request.urlopen(req, timeout=20).read()
        except Exception as e:  # never crash the bot because of Telegram
            print("telegram failed:", e, file=sys.stderr)

    return notify


# ---------------- data sources (public, no keys) ----------------
def from_binance():
    d = http_get("https://data-api.binance.vision/api/v3/klines"
                 "?symbol=BTCUSDT&interval=15m&limit=500")
    return [(int(k[0]), float(k[1]), float(k[2]), float(k[3]), float(k[4]), float(k[5])) for k in d]


def from_okx():
    d = http_get("https://www.okx.com/api/v5/market/candles?instId=BTC-USDT&bar=15m&limit=300")["data"]
    rows = [(int(k[0]), float(k[1]), float(k[2]), float(k[3]), float(k[4]), float(k[5])) for k in d]
    rows.sort(key=lambda x: x[0])
    return rows


def from_kraken():
    d = http_get("https://api.kraken.com/0/public/OHLC?pair=XBTUSDT&interval=15")["result"]
    key = [k for k in d if k != "last"][0]
    return [(int(k[0]) * 1000, float(k[1]), float(k[2]), float(k[3]), float(k[4]), float(k[6])) for k in d[key]]


def get_candles():
    now_ms = int(time.time() * 1000)
    for name, fn in (("binance", from_binance), ("okx", from_okx), ("kraken", from_kraken)):
        try:
            rows = [c for c in fn() if c[0] + TF_MS <= now_ms]  # closed candles only
            if len(rows) >= 100:
                return name, rows
        except Exception as e:
            print(f"data source {name} failed: {e}", file=sys.stderr)
    raise RuntimeError("no data source available")


# ---------------- indicators ----------------
def atr_series(c, n=ATR_LEN):
    out = [None] * len(c)
    trs = []
    prev_close = None
    atr = None
    for i, (_, _o, h, l, cl, _v) in enumerate(c):
        tr = h - l if prev_close is None else max(h - l, abs(h - prev_close), abs(l - prev_close))
        trs.append(tr)
        if i == n - 1:
            atr = sum(trs) / n
        elif i >= n:
            atr = (atr * (n - 1) + tr) / n
        if i >= n - 1:
            out[i] = atr
        prev_close = cl
    return out


# ---------------- state ----------------
def default_state():
    return {"last_ts": None, "equity": START_EQUITY, "range": None, "trade": None,
            "last_break_ts": 0, "last_heartbeat": None, "wins": 0, "losses": 0}


def load_state():
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE, encoding="utf-8") as f:
            s = default_state()
            s.update(json.load(f))
            return s
    return default_state()


def save_state(state):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2)


def ensure_trades_file():
    if not os.path.exists(TRADES_FILE):
        with open(TRADES_FILE, "w", newline="", encoding="utf-8") as f:
            csv.writer(f).writerow(TRADES_HEADER)


# ---------------- trading logic ----------------
def open_trade(c, i, direction, rng, a, state, notify):
    ts, _o, _h, _l, cl, _v = c[i]
    side = "LONG" if direction == 1 else "SHORT"
    if state["trade"] is not None:
        print(f"{utc(ts)} VOL breakout {side} ignored: a trade is already open")
        return
    entry = cl * (1 + direction * SLIP_PCT / 100)
    stop_range = rng["lo"] if direction == 1 else rng["hi"]
    stop_atr = entry - direction * STOP_ATR_MULT * a
    stop = max(stop_range, stop_atr) if direction == 1 else min(stop_range, stop_atr)
    risk = abs(entry - stop)
    if risk <= 0 or risk / entry < 0.0005:
        print(f"{utc(ts)} signal skipped: stop too tight")
        return
    tp = entry + direction * RR * risk
    equity = state["equity"]
    qty = equity * RISK_PCT / 100 / risk
    qty = min(qty, equity * MAX_LEVERAGE / entry)
    state["trade"] = {"dir": direction, "entry_ts": ts, "entry": entry, "stop": stop,
                      "tp": tp, "qty": qty}
    notify(f"Сигнал (бумажная сделка): пробой {'вверх' if direction == 1 else 'вниз'} на объёме.\n"
           f"{side} вход ~{entry:,.0f}, стоп {stop:,.0f}, цель {tp:,.0f} (2R).\n"
           f"Свеча закрылась {utc(ts)} UTC. Это виртуальная сделка, не совет.")


def manage_trade(candle, state, notify):
    tr = state["trade"]
    ts, _o, h, l, _cl, _v = candle
    if tr is None or ts <= tr["entry_ts"]:
        return
    d = tr["dir"]
    hit_stop = (l <= tr["stop"]) if d == 1 else (h >= tr["stop"])
    hit_tp = (h >= tr["tp"]) if d == 1 else (l <= tr["tp"])
    if not (hit_stop or hit_tp):
        return
    if hit_stop:  # if both are inside one candle, assume the stop was hit first
        px, reason = tr["stop"], "stop"
    else:
        px, reason = tr["tp"], "tp"
    px = px * (1 - d * SLIP_PCT / 100)
    qty = tr["qty"]
    pnl = d * (px - tr["entry"]) * qty - FEE_PCT / 100 * (tr["entry"] + px) * qty
    risk_usd = abs(tr["entry"] - tr["stop"]) * qty
    r_mult = pnl / risk_usd if risk_usd else 0.0
    state["equity"] += pnl
    state["wins" if pnl > 0 else "losses"] += 1
    with open(TRADES_FILE, "a", newline="", encoding="utf-8") as f:
        csv.writer(f).writerow([utc(ts), utc(tr["entry_ts"]), "LONG" if d == 1 else "SHORT",
                                round(tr["entry"], 2), round(px, 2), reason, round(qty, 6),
                                round(pnl, 2), round(r_mult, 2), round(state["equity"], 2)])
    state["trade"] = None
    notify(f"Сделка закрыта ({'цель' if reason == 'tp' else 'стоп'}): {pnl:+,.0f} USD "
           f"({r_mult:+.2f}R). Виртуальный счёт {state['equity']:,.0f} USD.")


def step(c, i, atr, state, notify):
    ts, _o, h, l, cl, v = c[i]
    manage_trade(c[i], state, notify)
    a = atr[i]
    if a is None or i < max(RANGE_MIN_LEN, VOL_LOOKBACK) + 1:
        return
    rng = state["range"]
    if rng is None:
        w = c[i - RANGE_MIN_LEN + 1: i + 1]
        if w[0][0] <= state["last_break_ts"]:
            return  # a new range must start after the last breakout
        hi = max(x[2] for x in w)
        lo = min(x[3] for x in w)
        if hi - lo <= RANGE_ATR_MULT * a:
            state["range"] = {"hi": hi, "lo": lo, "len": RANGE_MIN_LEN}
        return
    if cl > rng["hi"] or cl < rng["lo"]:
        direction = 1 if cl > rng["hi"] else -1
        avg_vol = sum(x[5] for x in c[i - VOL_LOOKBACK: i]) / VOL_LOOKBACK
        confirmed = avg_vol > 0 and v >= VOL_MULT * avg_vol
        state["range"] = None
        state["last_break_ts"] = ts
        if confirmed:
            open_trade(c, i, direction, rng, a, state, notify)
        else:
            print(f"{utc(ts)} WEAK breakout (volume below {VOL_MULT}x average), ignored")
        return
    new_hi, new_lo = max(rng["hi"], h), min(rng["lo"], l)
    if new_hi - new_lo > RANGE_ATR_MULT * a or rng["len"] + 1 > RANGE_MAX_LEN:
        state["range"] = None
    else:
        rng.update(hi=new_hi, lo=new_lo, len=rng["len"] + 1)


def process(c, state, notify):
    if state["last_ts"] is None:  # first run: start from now, no history trades
        state["last_ts"] = c[-1][0]
        notify(f"Бумажный бот запущен ({SYMBOL}, {TF_MIN}m, VOL-пробой диапазона, цель 2R). "
               f"Виртуальный счёт {state['equity']:,.0f} USD. Первая свеча: {utc(c[-1][0])} UTC.")
        return
    atr = atr_series(c)
    for i, k in enumerate(c):
        if k[0] > state["last_ts"]:
            step(c, i, atr, state, notify)
            state["last_ts"] = k[0]


def heartbeat(state, notify):
    now = datetime.now(timezone.utc)
    today = now.strftime("%Y-%m-%d")
    if now.hour >= HEARTBEAT_HOUR_UTC and state["last_heartbeat"] != today:
        tr = "есть открытая сделка" if state["trade"] else "открытых сделок нет"
        notify(f"Бот работает. Виртуальный счёт {state['equity']:,.0f} USD, "
               f"сделок: {state['wins'] + state['losses']} "
               f"(+{state['wins']} / -{state['losses']}), {tr}.")
        state["last_heartbeat"] = today


def main():
    notify = make_notifier()
    ensure_trades_file()
    state = load_state()
    try:
        src, c = get_candles()
    except Exception as e:
        print("ERROR:", e, file=sys.stderr)
        sys.exit(1)
    print(f"source={src}, candles={len(c)}, last closed={utc(c[-1][0])} UTC")
    process(c, state, notify)
    heartbeat(state, notify)
    save_state(state)


if __name__ == "__main__":
    main()
