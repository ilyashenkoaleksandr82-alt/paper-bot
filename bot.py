#!/usr/bin/env python3
"""
Paper bot (virtual trades only, no exchange keys). Two independent virtual accounts, 10 000 USD each:

[VOL] Vela indicator "BTC Sideways Range & Breakout Signals" (Pine v6):
  - range = highest high / lowest low of the previous 10 closed candles,
    active only if its height <= 3 x ATR(14) of the previous candle;
  - the range is fixed until a candle CLOSES beyond it;
  - confirmed breakout = that close with volume >= 2 x average volume of the previous 20 candles.
  Trade: enter at the close in the breakout direction, stop = opposite side of the range or
  1.5 x ATR (whichever is closer), take profit = 2R.

[EMA] "EMA candle confirmation" (interpretation of the video, tune the CONFIG below):
  - signal candle: body fully beyond EMA(20) (red below for short, green above for long)
    and its body is larger than the average body of the previous 5 candles;
  - the next candle must also open and close beyond the EMA (confirmation);
  - enter at the close of the confirmation candle, stop = extreme of the two candles,
    take profit = 3R, or exit when an opposite-colour candle closes back across the EMA.

[FCR] "First Candle Rule" (New York open), 1-minute execution:
  - range = high/low of the first 5-minute candle after the US open (09:30-09:35 New York time);
  - a 1-minute candle closes beyond the range, forming a fair value gap (3-candle imbalance);
  - price pulls back into the gap (retest), then an engulfing candle confirms the move;
  - enter at the close of the engulfing candle, stop 1 tick beyond the retest candle, take profit = 3R;
  - one trade per weekday, position closed at 16:00 New York time if neither stop nor target was hit.
  Costs are set separately (FCR_FEE_PCT / FCR_SLIP_PCT) and a gross R (before costs) is tracked as well.

[ORB1] setup 1 from the "+8256$ in November" video (same 09:30 New York first 5-minute candle):
  - the first 1-minute close beyond the range = breakout; then price retests the broken edge of the range;
  - entry at the close of the first "strong bar" in the breakout direction after the retest
    (body >= 1.5 x the average of the previous 10 candles and a close beyond the retest candle);
  - stop 1 tick beyond the extreme of the retest..entry candles, take profit = 2R.
[ORB2] setup 2 ("ace in the sleeve", one-candle rule): the same breakout but price does NOT come back to the range edge;
  - the first candle of the opposite colour after the breakout is boxed (high/low rectangle);
  - the rectangle is broken in the breakout direction, then retested, then a strong bar gives the entry;
  - stop beyond the retest..entry candles, take profit = 2R; up to 3 boxed candles per day.
  ORB2 is only taken while price has not come back to the range edge; each setup has its own account.

Risk 1% of the account per trade, one trade at a time per account.
Runs once per call (GitHub Actions cron), keeps state in state.json, journal in trades.csv.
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
from zoneinfo import ZoneInfo

# ---------------- CONFIG ----------------
SYMBOL = "BTCUSDT"
TF_MIN = 15
TF_MS = TF_MIN * 60 * 1000
# common
ATR_LEN = 14
RISK_PCT = 1.0          # % of the account risked per trade
START_EQUITY = 10000.0  # virtual dollars per account
FEE_PCT = 0.1           # per side
SLIP_PCT = 0.02         # per side, adverse
HEARTBEAT_HOUR_UTC = 6  # daily "bot is alive" message
STATE_FILE = "state.json"
TRADES_FILE = "trades.csv"
TRADES_HEADER = ["close_time_utc", "open_time_utc", "side", "entry", "exit",
                 "reason", "qty", "pnl_usd", "r_multiple", "equity_after", "strategy"]
LOGIC_VERSION = 2       # bump when VOL signal rules change (forces a silent range re-sync)
# VOL strategy
RANGE_MIN_LEN = 10      # candles in the range window
RANGE_ATR_MULT = 3.0    # max range height, in ATR(14)
VOL_LOOKBACK = 20       # average volume of previous N candles
VOL_MULT = 2.0          # breakout volume must be >= VOL_MULT x average
STOP_ATR_MULT = 1.5
RR = 2.0                # take profit = RR x risk
MAX_LEVERAGE = 3.0
# EMA strategy
EMA_LEN = 20
EMA_SIZE_LOOKBACK = 5   # signal candle body must exceed the average body of previous N candles
EMA_SIZE_MULT = 1.0
EMA_FULL_BODY = True    # whole candle body beyond the EMA (False: the candle may cross it)
EMA_CONFIRM = True      # next candle must also open and close beyond the EMA
EMA_RR = 3.0
EMA_EXIT = True         # exit when an opposite-colour candle closes back across the EMA
EMA_MAX_LEVERAGE = 1.0
# FCR strategy (US index idea applied to BTC: costs matter a lot with 1-minute stops, see gross R)
NY_TZ = ZoneInfo("America/New_York")
FCR_RR = 3.0
FCR_TICK = 0.01             # BTCUSDT tick size
FCR_FVG_MAX_DELAY = 5       # the gap must form within N candles after the breakout candle
FCR_CONFIRM_MAX = 15        # engulfing candle must come within N candles after the retest
FCR_ENTRY_DEADLINE_MIN = 11 * 60 + 30   # no new entries after 11:30 New York
FCR_SESSION_END_MIN = 16 * 60           # close the position at 16:00 New York
FCR_FEE_PCT = 0.04          # per side (futures-like)
FCR_SLIP_PCT = 0.01         # per side
FCR_MIN_RISK = 0.0003       # skip setups with a stop closer than 0.03% of price
FCR_MAX_LEVERAGE = 10.0
# ORB1 / ORB2 (the two setups from the first video; rules are my interpretation of the transcript)
ORB_RR = 2.0
ORB_STRONG_MULT = 1.5       # strong bar: body >= 1.5 x average body of the previous N candles
ORB_STRONG_LOOKBACK = 10
ORB_RETEST_MAX = 30         # candles allowed between a breakout and its retest
ORB_ENTRY_MAX = 15          # candles allowed between a retest and the strong bar
ORB_MAX_ATTEMPTS = 3        # ORB2: boxed candles tried per day
COSTS = {"VOL": (FEE_PCT, SLIP_PCT), "EMA": (FEE_PCT, SLIP_PCT), "FCR": (FCR_FEE_PCT, FCR_SLIP_PCT),
         "ORB1": (FCR_FEE_PCT, FCR_SLIP_PCT), "ORB2": (FCR_FEE_PCT, FCR_SLIP_PCT)}
MIN_RISK = {"VOL": 0.0005, "EMA": 0.0005, "FCR": FCR_MIN_RISK, "ORB1": FCR_MIN_RISK, "ORB2": FCR_MIN_RISK}
GROSS_TAGS = ("FCR", "ORB1", "ORB2")  # accounts that also show the result before costs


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


def from_binance_1m(pages=2):
    rows = []
    end = None
    for _ in range(pages):
        url = "https://data-api.binance.vision/api/v3/klines?symbol=BTCUSDT&interval=1m&limit=1000"
        if end:
            url += f"&endTime={end}"
        d = http_get(url)
        if not d:
            break
        part = [(int(k[0]), float(k[1]), float(k[2]), float(k[3]), float(k[4]), float(k[5])) for k in d]
        rows = part + rows
        end = part[0][0] - 1
    return rows


def from_okx_1m(pages=4):
    rows = []
    after = None
    for _ in range(pages):
        url = "https://www.okx.com/api/v5/market/candles?instId=BTC-USDT&bar=1m&limit=300"
        if after:
            url += f"&after={after}"
        d = http_get(url)["data"]
        if not d:
            break
        part = sorted((int(k[0]), float(k[1]), float(k[2]), float(k[3]), float(k[4]), float(k[5])) for k in d)
        rows = part + rows
        after = part[0][0]
    return rows


def get_candles_1m():
    now_ms = int(time.time() * 1000)
    for name, fn in (("binance", from_binance_1m), ("okx", from_okx_1m)):
        try:
            rows = sorted({k[0]: k for k in fn() if k[0] + 60000 <= now_ms}.values())
            if len(rows) >= 300:
                return name, rows
        except Exception as e:
            print(f"1m data source {name} failed: {e}", file=sys.stderr)
    raise RuntimeError("no 1m data source available")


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


def ema_series(c, n=EMA_LEN):
    alpha = 2.0 / (n + 1)
    out = []
    prev = None
    for k in c:
        prev = k[4] if prev is None else alpha * k[4] + (1 - alpha) * prev
        out.append(prev)
    return out


# ---------------- state ----------------
def new_account():
    return {"equity": START_EQUITY, "trade": None, "wins": 0, "losses": 0, "gross_r": 0.0}


def default_state():
    s = new_account()  # the root holds the [VOL] account
    s.update({"last_ts": None, "range": None, "last_break_ts": 0, "last_heartbeat": None,
              "logic": None, "ema": new_account(), "ema_on": False,
              "fcr": dict(new_account(), processed_ts=None),
              "orb1": dict(new_account(), processed_ts=None),
              "orb2": dict(new_account(), processed_ts=None)})
    return s


def load_state():
    s = default_state()
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE, encoding="utf-8") as f:
            s.update(json.load(f))
    return s


def save_state(state):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2)


def ensure_trades_file():
    if os.path.exists(TRADES_FILE):
        with open(TRADES_FILE, newline="", encoding="utf-8") as f:
            rows = list(csv.reader(f))
        if rows and rows[0] and rows[0][-1] != "strategy":  # migrate the old 10-column journal
            rows[0] = TRADES_HEADER
            rows[1:] = [r + ["VOL"] for r in rows[1:]]
            with open(TRADES_FILE, "w", newline="", encoding="utf-8") as f:
                csv.writer(f).writerows(rows)
        if rows:
            return
    with open(TRADES_FILE, "w", newline="", encoding="utf-8") as f:
        csv.writer(f).writerow(TRADES_HEADER)


# ---------------- trading engine (shared by all strategies) ----------------
def plan_trade(direction, close_px, stop_raw, rr, tag):
    """Entry (with slippage), risk per unit and target. None if the stop is unusable."""
    entry = close_px * (1 + direction * COSTS[tag][1] / 100)
    risk = abs(entry - stop_raw)
    wrong_side = (direction == 1 and stop_raw >= entry) or (direction == -1 and stop_raw <= entry)
    if wrong_side or risk <= 0 or risk / entry < MIN_RISK[tag]:
        return None
    return entry, risk, entry + direction * rr * risk


def open_position(acct, tag, ts, direction, close_px, stop_raw, rr, max_lev, notify, why):
    side = "LONG" if direction == 1 else "SHORT"
    if acct["trade"] is not None:
        print(f"{utc(ts)} [{tag}] {side} signal ignored: a trade is already open")
        return
    plan = plan_trade(direction, close_px, stop_raw, rr, tag)
    if plan is None:
        print(f"{utc(ts)} [{tag}] signal skipped: stop too tight")
        return
    entry, risk, tp = plan
    qty = acct["equity"] * RISK_PCT / 100 / risk
    qty = min(qty, acct["equity"] * max_lev / entry)
    acct["trade"] = {"dir": direction, "entry_ts": ts, "entry": entry, "entry_raw": close_px,
                     "stop": stop_raw, "tp": tp, "qty": qty}
    notify(f"Сигнал [{tag}] (бумажная сделка): {why}.\n"
           f"{side} вход ~{entry:,.0f}, стоп {stop_raw:,.0f}, цель {tp:,.0f} ({rr:g}R).\n"
           f"Свеча закрылась {utc(ts)} UTC. Это виртуальная сделка, не совет.")


def close_position(acct, tag, ts, px_raw, reason, notify):
    tr = acct["trade"]
    fee, slip = COSTS[tag]
    d = tr["dir"]
    px = px_raw * (1 - d * slip / 100)
    qty = tr["qty"]
    pnl = d * (px - tr["entry"]) * qty - fee / 100 * (tr["entry"] + px) * qty
    risk_usd = abs(tr["entry"] - tr["stop"]) * qty
    r_mult = pnl / risk_usd if risk_usd else 0.0
    entry_raw = tr.get("entry_raw", tr["entry"])
    risk_raw = abs(entry_raw - tr["stop"])
    gross_r = d * (px_raw - entry_raw) / risk_raw if risk_raw else 0.0
    acct["equity"] += pnl
    acct["wins" if pnl > 0 else "losses"] += 1
    acct["gross_r"] = acct.get("gross_r", 0.0) + gross_r
    with open(TRADES_FILE, "a", newline="", encoding="utf-8") as f:
        csv.writer(f).writerow([utc(ts), utc(tr["entry_ts"]), "LONG" if d == 1 else "SHORT",
                                round(tr["entry"], 2), round(px, 2), reason, round(qty, 6),
                                round(pnl, 2), round(r_mult, 2), round(acct["equity"], 2), tag])
    acct["trade"] = None
    word = {"tp": "цель", "stop": "стоп", "ema": "выход по EMA", "eod": "конец сессии"}[reason]
    extra = f", до издержек {gross_r:+.2f}R" if tag in GROSS_TAGS else ""
    notify(f"Сделка закрыта [{tag}] ({word}): {pnl:+,.0f} USD ({r_mult:+.2f}R{extra}). "
           f"Виртуальный счёт {tag}: {acct['equity']:,.0f} USD.")


def manage_trade(acct, tag, candle, ema_val, notify):
    tr = acct["trade"]
    ts, o, h, l, cl, _v = candle
    if tr is None or ts <= tr["entry_ts"]:
        return
    d = tr["dir"]
    hit_stop = (l <= tr["stop"]) if d == 1 else (h >= tr["stop"])
    hit_tp = (h >= tr["tp"]) if d == 1 else (l <= tr["tp"])
    px = reason = None
    if hit_stop:  # if both are inside one candle, assume the stop was hit first
        px, reason = tr["stop"], "stop"
    elif hit_tp:
        px, reason = tr["tp"], "tp"
    elif tag == "EMA" and EMA_EXIT and ema_val is not None:
        if d == -1 and cl > o and cl > ema_val:
            px, reason = cl, "ema"
        elif d == 1 and cl < o and cl < ema_val:
            px, reason = cl, "ema"
    if px is not None:
        close_position(acct, tag, ts, px, reason, notify)


# ---------------- [VOL] strategy ----------------
def vela_range_step(c, i, atr, rng):
    """Exact replica of the Vela indicator for closed candle i.
    Returns (new_range, event). event is None or (direction, confirmed, range_used)."""
    n = RANGE_MIN_LEN
    if i < max(n, VOL_LOOKBACK) + 1 or atr[i - 1] is None:
        return rng, None
    _ts, _o, _h, _l, cl, v = c[i]
    if rng is None:
        window = c[i - n:i]  # previous N candles, current one excluded
        hi = max(x[2] for x in window)
        lo = min(x[3] for x in window)
        if hi - lo <= atr[i - 1] * RANGE_ATR_MULT:
            rng = {"hi": hi, "lo": lo}
    if rng is None:
        return None, None
    if cl > rng["hi"]:
        direction = 1
    elif cl < rng["lo"]:
        direction = -1
    else:
        return rng, None
    avg_vol = sum(x[5] for x in c[i - VOL_LOOKBACK:i]) / VOL_LOOKBACK
    confirmed = avg_vol > 0 and v >= avg_vol * VOL_MULT
    return None, (direction, confirmed, rng)  # any breakout resets the range


def resync_range(c, atr, state):
    """Rebuild the range state by replaying history silently (no trades, no messages)."""
    rng = None
    for i, k in enumerate(c):
        if state["last_ts"] is not None and k[0] > state["last_ts"]:
            break
        rng, _ = vela_range_step(c, i, atr, rng)
    state["range"] = rng


def step_vol(c, i, atr, state, notify):
    ts = c[i][0]
    manage_trade(state, "VOL", c[i], None, notify)
    rng, ev = vela_range_step(c, i, atr, state["range"])
    state["range"] = rng
    if ev is None:
        return
    direction, confirmed, used = ev
    state["last_break_ts"] = ts
    if not confirmed:
        print(f"{utc(ts)} [VOL] WEAK breakout (volume below {VOL_MULT}x average), ignored")
        return
    cl = c[i][4]
    entry = cl * (1 + direction * SLIP_PCT / 100)
    stop_range = used["lo"] if direction == 1 else used["hi"]
    stop_atr = entry - direction * STOP_ATR_MULT * atr[i]
    stop = max(stop_range, stop_atr) if direction == 1 else min(stop_range, stop_atr)
    why = f"пробой {'вверх' if direction == 1 else 'вниз'} диапазона на объёме"
    open_position(state, "VOL", ts, direction, cl, stop, RR, MAX_LEVERAGE, notify, why)


# ---------------- [EMA] strategy ----------------
def ema_signal_candle(c, ema, j, direction):
    """True if candle j qualifies as the signal candle (direction -1 short, +1 long)."""
    if j < EMA_SIZE_LOOKBACK:
        return False
    _ts, o, _h, _l, cl, _v = c[j]
    avg_body = sum(abs(x[4] - x[1]) for x in c[j - EMA_SIZE_LOOKBACK:j]) / EMA_SIZE_LOOKBACK
    if not abs(cl - o) > avg_body * EMA_SIZE_MULT:
        return False
    if direction == -1:
        return cl < o and cl < ema[j] and (not EMA_FULL_BODY or o < ema[j])
    return cl > o and cl > ema[j] and (not EMA_FULL_BODY or o > ema[j])


def ema_signal(c, ema, i, direction):
    if not EMA_CONFIRM:
        return ema_signal_candle(c, ema, i, direction)
    if i < 1 or not ema_signal_candle(c, ema, i - 1, direction):
        return False
    _ts, o, _h, _l, cl, _v = c[i]
    if direction == -1:
        return o < ema[i] and cl < ema[i]
    return o > ema[i] and cl > ema[i]


def step_ema(c, i, ema, state, notify):
    acct = state["ema"]
    was_flat = acct["trade"] is None  # like the Pine strategy: no re-entry on the exit candle
    manage_trade(acct, "EMA", c[i], ema[i], notify)
    if not was_flat or i < EMA_SIZE_LOOKBACK + 1:
        return
    ts, _o, h, l, cl, _v = c[i]
    for direction in (-1, 1):
        if ema_signal(c, ema, i, direction):
            if direction == -1:
                stop = max(h, c[i - 1][2]) if EMA_CONFIRM else h
            else:
                stop = min(l, c[i - 1][3]) if EMA_CONFIRM else l
            why = (f"свеча закрылась телом {'ниже' if direction == -1 else 'выше'} "
                   f"EMA({EMA_LEN}), подтверждение следующей свечой")
            open_position(acct, "EMA", ts, direction, cl, stop, EMA_RR, EMA_MAX_LEVERAGE, notify, why)
            return


# ---------------- daily New-York-open strategies: FCR, ORB1, ORB2 ----------------
def ny_minute(ts_ms):
    """(date, minutes since local midnight) in New York time, DST-aware."""
    dt = datetime.fromtimestamp(ts_ms / 1000, tz=NY_TZ)
    return dt.date(), dt.hour * 60 + dt.minute


def fcr_days(c1):
    days = {}
    for k in c1:
        day, mins = ny_minute(k[0])
        if day.weekday() < 5:  # US session days only
            days.setdefault(day, []).append((k, mins))
    return days


def day_range(loc, cs):
    """High/low of the first 5-minute candle (09:30-09:35 New York) and the index of the next candle."""
    rng_idx = [j for j, m in enumerate(loc) if 570 <= m < 575]
    if len(rng_idx) < 5:
        return None
    hi = max(cs[j][2] for j in rng_idx)
    lo = min(cs[j][3] for j in rng_idx)
    start = next((j for j, m in enumerate(loc) if m >= 575), None)
    if start is None:
        return None
    return hi, lo, start


def first_breakout(cs, loc, start, hi, lo):
    """First 1-minute close beyond the range: (index, direction) or None."""
    for j in range(start, len(cs)):
        if loc[j] >= FCR_ENTRY_DEADLINE_MIN:
            return None
        if cs[j][4] > hi:
            return j, 1
        if cs[j][4] < lo:
            return j, -1
    return None


def finish_day_trade(cs, loc, e, d, stop, tag, rr):
    """Entry at the close of candle e; walk forward to the outcome (stop first if both in one candle;
    flat at 16:00 New York)."""
    entry_raw = cs[e][4]
    plan = plan_trade(d, entry_raw, stop, rr, tag)
    if plan is None:
        return None
    tp = plan[2]
    res = {"dir": d, "entry_ts": cs[e][0], "entry_raw": entry_raw, "stop": stop, "tp": tp,
           "exit_ts": None, "exit_raw": None, "reason": None}
    for j in range(e + 1, len(cs)):
        if loc[j] >= FCR_SESSION_END_MIN:
            res.update(exit_ts=cs[j - 1][0], exit_raw=cs[j - 1][4], reason="eod")
            break
        k = cs[j]
        hit_stop = (k[3] <= stop) if d == 1 else (k[2] >= stop)
        hit_tp = (k[2] >= tp) if d == 1 else (k[3] <= tp)
        if hit_stop:
            res.update(exit_ts=k[0], exit_raw=stop, reason="stop")
            break
        if hit_tp:
            res.update(exit_ts=k[0], exit_raw=tp, reason="tp")
            break
    return res


# ----- [FCR] first candle rule: breakout -> fair value gap -> retest -> engulfing -----
def fcr_sim(cm):
    cs = [x[0] for x in cm]
    loc = [x[1] for x in cm]
    base = day_range(loc, cs)
    if base is None:
        return None
    hi, lo, start = base
    bk = first_breakout(cs, loc, start, hi, lo)
    if bk is None:
        return None
    b, d = bk
    # fair value gap (3 candles) formed by the breakout move
    m = gap_lo = gap_hi = None
    for j in range(max(b, 2), min(b + FCR_FVG_MAX_DELAY, len(cs) - 1) + 1):
        if d == 1 and cs[j][3] > cs[j - 2][2]:
            m, gap_lo, gap_hi = j, cs[j - 2][2], cs[j][3]
            break
        if d == -1 and cs[j][2] < cs[j - 2][3]:
            m, gap_lo, gap_hi = j, cs[j][2], cs[j - 2][3]
            break
    if m is None:
        return None
    # retest: price comes back into the gap
    r = None
    for j in range(m + 1, len(cs)):
        if loc[j] >= FCR_ENTRY_DEADLINE_MIN:
            return None
        if (d == 1 and cs[j][4] < gap_lo) or (d == -1 and cs[j][4] > gap_hi):
            return None  # closed through the whole gap: setup is dead
        if (d == 1 and cs[j][3] <= gap_hi) or (d == -1 and cs[j][2] >= gap_lo):
            r = j
            break
    if r is None:
        return None
    # confirmation: engulfing candle after the retest candle
    e = None
    for j in range(r + 1, min(r + 1 + FCR_CONFIRM_MAX, len(cs))):
        if loc[j] >= FCR_ENTRY_DEADLINE_MIN:
            return None
        k, prev = cs[j], cs[j - 1]
        if (d == 1 and k[4] < gap_lo) or (d == -1 and k[4] > gap_hi):
            return None
        if d == 1 and k[4] > k[1] and k[4] > prev[2]:
            e = j
            break
        if d == -1 and k[4] < k[1] and k[4] < prev[3]:
            e = j
            break
    if e is None:
        return None
    stop = cs[r][3] - FCR_TICK if d == 1 else cs[r][2] + FCR_TICK
    return finish_day_trade(cs, loc, e, d, stop, "FCR", FCR_RR)


# ----- [ORB1] / [ORB2]: the two setups from the first video -----
def is_strong(cs, j, d):
    """Strong bar in direction d: coloured candle with a big body compared to the previous ones."""
    if j < ORB_STRONG_LOOKBACK:
        return False
    o, cl = cs[j][1], cs[j][4]
    if (d == 1 and cl <= o) or (d == -1 and cl >= o):
        return False
    avg = sum(abs(x[4] - x[1]) for x in cs[j - ORB_STRONG_LOOKBACK:j]) / ORB_STRONG_LOOKBACK
    return abs(cl - o) >= avg * ORB_STRONG_MULT


def retest_then_strong(cs, loc, after, d, edge, dead_lo, dead_hi, tag):
    """After index `after`: wait for price to touch `edge` (retest), then for a strong bar that closes beyond
    the retest candle. The setup dies if a candle closes beyond dead_lo / dead_hi (the far side).
    Returns a trade dict, None (setup failed) or "pending" (the data ends before the waiting window is over)."""
    r = None
    for j in range(after + 1, min(after + 1 + ORB_RETEST_MAX, len(cs))):
        if loc[j] >= FCR_ENTRY_DEADLINE_MIN:
            return None
        if (d == 1 and cs[j][4] < dead_lo) or (d == -1 and cs[j][4] > dead_hi):
            return None
        if (d == 1 and cs[j][3] <= edge) or (d == -1 and cs[j][2] >= edge):
            r = j
            break
    if r is None:
        return "pending" if after + 1 + ORB_RETEST_MAX > len(cs) else None
    for j in range(r + 1, min(r + 1 + ORB_ENTRY_MAX, len(cs))):
        if loc[j] >= FCR_ENTRY_DEADLINE_MIN:
            return None
        if (d == 1 and cs[j][4] < dead_lo) or (d == -1 and cs[j][4] > dead_hi):
            return None
        beyond = cs[j][4] > cs[r][2] if d == 1 else cs[j][4] < cs[r][3]
        if is_strong(cs, j, d) and beyond:
            if d == 1:
                stop = min(cs[x][3] for x in range(r, j + 1)) - FCR_TICK
            else:
                stop = max(cs[x][2] for x in range(r, j + 1)) + FCR_TICK
            return finish_day_trade(cs, loc, j, d, stop, tag, ORB_RR)
    return "pending" if r + 1 + ORB_ENTRY_MAX > len(cs) else None


def orb1_sim(cm):
    """Setup 1: breakout of the first-candle range, retest of the broken edge, strong bar."""
    cs = [x[0] for x in cm]
    loc = [x[1] for x in cm]
    base = day_range(loc, cs)
    if base is None:
        return None
    hi, lo, start = base
    bk = first_breakout(cs, loc, start, hi, lo)
    if bk is None:
        return None
    b, d = bk
    edge = hi if d == 1 else lo
    res = retest_then_strong(cs, loc, b, d, edge, lo, hi, "ORB1")
    return res if isinstance(res, dict) else None


def orb2_sim(cm):
    """Setup 2: the breakout is NOT retested; the first opposite-coloured candle is boxed, its box is
    broken, retested, and a strong bar gives the entry."""
    cs = [x[0] for x in cm]
    loc = [x[1] for x in cm]
    base = day_range(loc, cs)
    if base is None:
        return None
    hi, lo, start = base
    bk = first_breakout(cs, loc, start, hi, lo)
    if bk is None:
        return None
    b, d = bk
    edge = hi if d == 1 else lo
    attempts = 0
    j = b + 1
    while j < len(cs) and attempts < ORB_MAX_ATTEMPTS:
        if loc[j] >= FCR_ENTRY_DEADLINE_MIN:
            return None
        k = cs[j]
        if (d == 1 and k[3] <= edge) or (d == -1 and k[2] >= edge):
            return None  # price came back to the range edge: that day belongs to setup 1
        opposite = (d == 1 and k[4] < k[1]) or (d == -1 and k[4] > k[1])
        if not opposite:
            j += 1
            continue
        attempts += 1
        mlo, mhi = k[3], k[2]  # the "rectangle"
        # the box must be broken in the breakout direction (a close beyond its far side kills the attempt)
        q = None
        nxt = j + 1
        for t in range(j + 1, len(cs)):
            if loc[t] >= FCR_ENTRY_DEADLINE_MIN:
                return None
            if (d == -1 and cs[t][4] < mlo) or (d == 1 and cs[t][4] > mhi):
                q = t
                break
            if (d == -1 and cs[t][4] > mhi) or (d == 1 and cs[t][4] < mlo):
                nxt = t + 1
                break
        else:
            return None
        if q is not None:
            box_edge = mlo if d == -1 else mhi
            res = retest_then_strong(cs, loc, q, d, box_edge, mlo, mhi, "ORB2")
            if isinstance(res, dict):
                return res
            if res == "pending":
                return None  # wait for more data before judging this attempt
            nxt = q + 1  # failed attempt: look for the next boxed candle after the break
        j = nxt
    return None


def why_fcr(res):
    return (f"правило первой свечи (NY 09:30): пробой {'вверх' if res['dir'] == 1 else 'вниз'}, "
            f"гэп справедливой стоимости, ретест и поглощающая свеча")


def why_orb1(res):
    return (f"сетап 1 (первая 5-минутная свеча NY): пробой {'вверх' if res['dir'] == 1 else 'вниз'}, "
            f"ретест границы и сильная свеча")


def why_orb2(res):
    return (f"сетап 2 «туз в рукаве»: пробой {'вверх' if res['dir'] == 1 else 'вниз'} без ретеста, "
            f"свеча противоположного цвета в прямоугольнике, её пробой, ретест и сильная свеча")


DAILY = (("fcr", "FCR", fcr_sim, FCR_RR, why_fcr),
         ("orb1", "ORB1", orb1_sim, ORB_RR, why_orb1),
         ("orb2", "ORB2", orb2_sim, ORB_RR, why_orb2))


def daily_apply(c1, state, notify, key, tag, sim, rr, why):
    acct = state[key]
    events = []
    for _day, cm in sorted(fcr_days(c1).items()):
        res = sim(cm)
        if res is None:
            continue
        events.append((res["entry_ts"], 1, res))
        if res["exit_ts"] is not None:
            events.append((res["exit_ts"], 0, res))
    events.sort(key=lambda e: (e[0], e[1]))
    for ts, is_entry, res in events:
        if ts <= acct["processed_ts"]:
            continue
        if is_entry:
            open_position(acct, tag, ts, res["dir"], res["entry_raw"], res["stop"],
                          rr, FCR_MAX_LEVERAGE, notify, why(res))
        else:
            tr = acct["trade"]
            if tr is not None and tr["entry_ts"] == res["entry_ts"]:
                close_position(acct, tag, ts, res["exit_raw"], res["reason"], notify)
    acct["processed_ts"] = c1[-1][0]


def fcr_apply(c1, state, notify):
    daily_apply(c1, state, notify, "fcr", "FCR", fcr_sim, FCR_RR, why_fcr)


INTRO = {
    "fcr": lambda: (f"Добавлена стратегия [FCR]: правило первой свечи (открытие США, NY 09:30-09:35), "
                    f"1-минутные свечи, цель {FCR_RR:g}R, отдельный счёт {START_EQUITY:,.0f} USD. Идея придумана "
                    f"для индексов США, на BTC издержки сильно давят на короткие стопы, поэтому бот показывает "
                    f"и результат до издержек."),
    "orb1": lambda: (f"Добавлены два сетапа из видео про +8256$: [ORB1] пробой первой 5-минутной свечи, ретест и "
                     f"сильная свеча; [ORB2] «туз в рукаве» (пробой без ретеста, свеча противоположного цвета в "
                     f"прямоугольнике). Цель {ORB_RR:g}R, у каждого свой счёт {START_EQUITY:,.0f} USD. "
                     f"Правила собраны по расшифровке, часть деталей (что такое сильная свеча) я определил сам."),
}


def process_fcr(state, notify):
    src, c1 = get_candles_1m()
    print(f"[daily] 1m source={src}, candles={len(c1)}, last={utc(c1[-1][0])} UTC")
    told_orb = False
    for key, tag, sim, rr, why in DAILY:
        acct = state[key]
        try:
            if acct["processed_ts"] is None:  # first run: start from now, no history trades
                acct["processed_ts"] = c1[-1][0]
                if key in INTRO:
                    notify(INTRO[key]())
                elif not told_orb:
                    told_orb = True
                continue
            daily_apply(c1, state, notify, key, tag, sim, rr, why)
        except Exception as e:  # one broken experiment must not stop the others
            print(f"[{tag}] skipped: {e}", file=sys.stderr)


# ---------------- main loop ----------------
def process(c, state, notify):
    atr = atr_series(c)
    ema = ema_series(c)
    if state["last_ts"] is None:  # first run: replay history silently, start from now
        resync_range(c, atr, state)
        state["last_ts"] = c[-1][0]
        state["logic"] = LOGIC_VERSION
        state["ema_on"] = True
        notify(f"Бумажный бот запущен ({SYMBOL}, {TF_MIN}m). Два виртуальных счёта по "
               f"{START_EQUITY:,.0f} USD: [VOL] пробой диапазона на объёме (цель 2R) и "
               f"[EMA] свечи за EMA({EMA_LEN}) (цель {EMA_RR:g}R). "
               f"Первая свеча: {utc(c[-1][0])} UTC.")
        return
    if state.get("logic") != LOGIC_VERSION:  # VOL rules changed: re-sync the range, keep open trade
        resync_range(c, atr, state)
        state["logic"] = LOGIC_VERSION
        notify("Бот обновлён: правила [VOL] теперь совпадают с индикатором Vela. "
               "Открытая сделка (если есть) и счёт сохранены.")
    if not state.get("ema_on"):
        state["ema_on"] = True
        notify(f"Добавлена вторая стратегия [EMA]: свечи за EMA({EMA_LEN}), цель {EMA_RR:g}R, "
               f"отдельный виртуальный счёт {START_EQUITY:,.0f} USD. Счёт [VOL] и его сделки не затронуты.")
    for i, k in enumerate(c):
        if k[0] > state["last_ts"]:
            step_vol(c, i, atr, state, notify)
            step_ema(c, i, ema, state, notify)
            state["last_ts"] = k[0]


def account_line(tag, acct):
    tr = "есть открытая сделка" if acct["trade"] else "открытых сделок нет"
    gross = f", до издержек {acct.get('gross_r', 0.0):+.1f}R" if tag in GROSS_TAGS else ""
    return (f"[{tag}] счёт {acct['equity']:,.0f} USD, сделок: {acct['wins'] + acct['losses']} "
            f"(+{acct['wins']} / -{acct['losses']}){gross}, {tr}.")


def heartbeat(state, notify):
    now = datetime.now(timezone.utc)
    today = now.strftime("%Y-%m-%d")
    if now.hour >= HEARTBEAT_HOUR_UTC and state["last_heartbeat"] != today:
        rg = state["range"]
        rg_txt = f"Активный диапазон: {rg['lo']:,.0f}-{rg['hi']:,.0f}." if rg else "Активного диапазона нет."
        notify("Бот работает.\n" + account_line("VOL", state) + "\n"
               + account_line("EMA", state["ema"]) + "\n"
               + account_line("FCR", state["fcr"]) + "\n"
               + account_line("ORB1", state["orb1"]) + "\n"
               + account_line("ORB2", state["orb2"]) + "\n" + rg_txt)
        state["last_heartbeat"] = today


def main():
    notify = make_notifier()
    state = load_state()
    ensure_trades_file()
    try:
        src, c = get_candles()
    except Exception as e:
        print("ERROR:", e, file=sys.stderr)
        sys.exit(1)
    print(f"source={src}, candles={len(c)}, last closed={utc(c[-1][0])} UTC")
    process(c, state, notify)
    try:  # the experimental FCR account must never break the other two
        process_fcr(state, notify)
    except Exception as e:
        print("FCR skipped:", e, file=sys.stderr)
    heartbeat(state, notify)
    save_state(state)


if __name__ == "__main__":
    main()
