#!/usr/bin/env python3
"""
RSI Setup Tracker scanner (4H, Daily, Weekly) -> Telegram.

Python port of the TradingView long/short trackers (B+D, S, E / S+D, R, E, plus green/red line alerts).
Data: Yahoo Finance. 4H bars are rebuilt from 1h data; Daily and Weekly use Yahoo daily/weekly bars.
Only CLOSED bars are evaluated.

Each alert carries: risk to the line, distance to EMA200 (and reward/risk), a 0-5 quality score,
and the status of the same side on the other timeframes (multi-timeframe agreement).
A daily summary of all active lines is sent once a day, and every alert is appended to alert_log.csv.

Setup (once):   py -m pip install yfinance pandas numpy
Telegram creds: environment variables TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID (never hardcode them here).
Test run:       py rsi_tracker_scanner.py --dry-run
Real run:       py rsi_tracker_scanner.py          (schedule it hourly; duplicates are suppressed)
"""
import argparse
import csv
import html
import json
import os
import sys
import urllib.parse
import urllib.request
from datetime import datetime, timezone

import numpy as np
import pandas as pd
import yfinance as yf

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

# ---------------------------------------------------------------- tickers
TICKERS_CFG = {
    "NIFTY50": "^NSEI",
    "BANKNIFTY": "^NSEBANK",
    "SPX": "^GSPC",
    "NAS100": "^NDX",
    "DJ30": "^DJI",
    "RUSSELL2000": "^RUT",
    "GER40": "^GDAXI",
    "FRA40": "^FCHI",
    "UK100": "^FTSE",
    "JPN225": "^N225",
    "NL25": "^AEX",
    "IT40": "FTSEMIB.MI",

    "USDCAD": "USDCAD=X",
    "USDJPY": "USDJPY=X",
    "GBPUSD": "GBPUSD=X",
    "EURUSD": "EURUSD=X",
    "USDCHF": "USDCHF=X",
    "AUDUSD": "AUDUSD=X",
    "NZDUSD": "NZDUSD=X",

    "XAUUSD": "GC=F",
    "SILVER": "SI=F",
    "COPPER": "HG=F",
    "USOIL": "CL=F",
    "ALUMINIUM": "ALI=F",

    "AUS200": "^AXJO",
    "CHINA50": "FXI",

    # US shares (Yahoo symbols)
    "NFLX": "NFLX", "META": "META", "DIS": "DIS", "BKNG": "BKNG", "AAPL": "AAPL",
    "GOOGL": "GOOGL", "HD": "HD", "ORCL": "ORCL", "KO": "KO", "MCO": "MCO",
    "TMUS": "TMUS", "WMT": "WMT", "AMZN": "AMZN", "LLY": "LLY", "CAT": "CAT",
    "MCD": "MCD", "ASML": "ASML", "TSM": "TSM", "SNDK": "SNDK", "MSFT": "MSFT",
    "IDXX": "IDXX", "CDNS": "CDNS", "FTNT": "FTNT", "GD": "GD", "AVGO": "AVGO",
    "NVDA": "NVDA", "PANW": "PANW", "TSLA": "TSLA", "BX": "BX", "MSTR": "MSTR",

    # Crypto (24/7)
    "BTCUSD": "BTC-USD", "ETHUSD": "ETH-USD", "SOLUSD": "SOL-USD", "XRPUSD": "XRP-USD",

    # Dollar index, yen futures, volatility indices
    "DXY": "DX-Y.NYB", "6J1!": "6J=F", "VIX": "^VIX", "INDIAVIX": "^INDIAVIX",
}

# Round-the-clock markets: 4H bars anchored to a fixed UTC hour. Everything else: anchored to each day's session open.
CONTINUOUS = {"USDCAD", "USDJPY", "GBPUSD", "EURUSD", "USDCHF", "AUDUSD", "NZDUSD",
              "XAUUSD", "SILVER", "COPPER", "USOIL", "DXY", "6J1!"}
CRYPTO = {"BTCUSD", "ETHUSD", "SOLUSD", "XRPUSD"}   # 24/7: 4H bars open 00,04,08,12,16,20 UTC; weekly bar runs Mon-Sun
FX_ANCHOR_HOUR_UTC = 1   # 4H bars open 01,05,09,13,17,21 UTC. CHECK against your TradingView chart; change if bars differ.

# ---------------------------------------------------------------- parameters (same defaults as the Pine scripts)
P = dict(
    rsi_len=28, ma_len=14, fast=20, slow=200, mid=60, atr_len=14,
    os=30.0, lvl1=45.0, lvl2=50.0, ext=22.0, ext_window=60, sustain=2,
    need_ma=True, need_ema20=True,
    watch_bars=24, fail_expiry=80, max_attempts=2, break_on_close=True,
    arm_bars=120, sup_tol_mult=0.3, sup_bull=True, keep_on_fail=True, only_bd=True,
)
SEND_EVENTS = {"B+D", "S", "E"}      # per side; add "WATCH" to also send those
LINE_ALERTS = True                   # green/red line: when it starts (B, B2), when it breaks (FAIL), when EMA200 is reached (TARGET)
if LINE_ALERTS:
    SEND_EVENTS |= {"B", "B2", "FAIL", "TARGET"}
TIMEFRAMES = ["4H", "D", "W"]
LOOKBACK = {"4H": 4, "D": 3, "W": 2, "15M": 3}   # closed bars to look back each run (dedupe prevents repeats)
FAST_TF, FAST_MIN = "15M", 15      # --fast mode timeframe (was 5M until 2026-11-12)
FAST_TICKERS = ["BTCUSD", "ETHUSD", "XAUUSD", "SILVER", "NAS100"]   # --fast mode: only these get paper trades (and eToro demo orders) on E
FAST_SYMBOL = {"NAS100": "NQ=F", "SPX": "ES=F", "DJ30": "YM=F", "RUSSELL2000": "RTY=F"}   # 15-minute data from the near-24h futures instead of the US-hours-only cash index
EXT_LEVEL = {"15M": 22.0, "4H": 22.0, "D": 22.0, "W": 22.0}   # RSI extreme that arms E: 22 / 78 on every timeframe (was 20 / 80; 4H tested slightly worse, kept by choice)
E_CROSS = {"15M": 50.0}   # E fires when RSI crosses above this (below 100 minus this for shorts); other timeframes use the BUY level (45 / 55)
FX = {"USDCAD", "USDJPY", "GBPUSD", "EURUSD", "USDCHF", "AUDUSD", "NZDUSD"}
FX_STOP_ROOM_ATR = 0.5     # currency pairs: stop this many ATR beyond the low/high (tested: saves some wick stop-outs)
FAST_WATCH = ["BTCUSD", "XRPUSD", "ETHUSD", "SOLUSD",                                   # 15M alerts: the TradingView watchlist
              "GBPUSD", "EURUSD", "USDJPY", "USDCAD", "USDCHF",
              "XAUUSD", "JPN225", "AUDUSD", "NZDUSD", "AUS200", "GER40", "SPX", "UK100", "DJ30", "FRA40", "NAS100",
              "SILVER", "COPPER", "ALUMINIUM", "RUSSELL2000", "NL25", "IT40", "USOIL",
              "NIFTY50", "BANKNIFTY"]
DEMO_EVENTS = {"B+D", "S", "E"}
# K = a squeeze ("coil"): same rule as rsi_coil_k_v1.pine. It says nothing about direction. Sent for these timeframes only.
COIL = dict(rsi_lo=40.0, rsi_hi=60.0, rank_len=100, rank_max=25.0, gap_atr=1.5, near_atr=1.0, min_bars=3, cool=20)
COIL_TFS = ()     # K alerts switched OFF (2026-11-18: tested as noise, no edge). Set ("4H", "D") to turn them back on.
# C = confirmation: after an RSI extreme (same level as E) a CLOSE beyond the EMA100 by margin x ATR in the trade direction (candle in that direction too),
# first one per setup. Same rule as rsi_e100_confirm_v1.pine. Sent for these timeframes and instruments only. Set C_TFS = () to turn it off.
# C needs a SYMPTOM from the tracker on the same side: the green / red line is on the chart, or an E fired within the last `win` bars.
# Same rule as the C block in rsi_setup_tracker_1h_v4.pine / rsi_setup_tracker_short_1h_v4.pine (what you see on the chart is what is sent).
CONF = dict(ema=100, margin=0.5, win=40)
C_TFS = ("4H", "D", "W")
C_NAMES = ["NIFTY50", "BANKNIFTY", "SPX", "NAS100", "DJ30", "RUSSELL2000", "GER40", "FRA40", "UK100", "JPN225", "NL25", "IT40"]
# X = EMA100 break: a 4H candle CLOSES beyond the EMA100 by margin x ATR, up or down, with or without any RSI symptom. The next X is always the
# other direction (price must close beyond the line on the other side), so chop around the line does not repeat it. Same rule as
# rsi_ema100_break_v1.pine. For these instruments it replaces the 4H C message (C stays on Daily / Weekly). Set X_NAMES = [] to turn it off.
BREAK = dict(ema=100, margin=0.5)
X_TF = "4H"
X_NAMES = ["NIFTY50", "BANKNIFTY", "SPX", "NAS100", "DJ30", "RUSSELL2000", "GER40", "FRA40", "UK100", "JPN225", "NL25", "IT40",
           "AUS200", "SILVER", "XAUUSD"]
# X reads near-24h futures for these: the cash index trades only part of the day, so its 4H EMA100 sits far from the one on a CFD chart.
X_SYMBOL = {"NAS100": "NQ=F", "SPX": "ES=F", "DJ30": "YM=F", "RUSSELL2000": "RTY=F", "JPN225": "NIY=F"}
# P = the pink marks of rsi_ema_heavy_v1.pine ("tiring"), on closed Daily candles. While PINK_ONLY is True it is the ONLY thing sent to Telegram:
# no E / B / line / C / EMA100 break alerts and no daily summary. Set PINK_ONLY = False to get all of those back.
PINK_ONLY = True
PINK = dict(slope=3, look=20, quiet=5, gap=5)   # gap: a mark is "new" only if the same kind was absent for the previous 5 candles
PINK_NAMES = list(FAST_WATCH) + ["DXY"]         # the TradingView watchlist plus the dollar index
# D = the divergence label of the same Pine script, sent in the same daily summary (same defaults as its "Divergence" settings)
DIV = dict(ext=35.0, look=40, gap=8, major=100)
# Weekly / monthly EMA20 colour changes and TIRING, same rules as the W / M marks of rsi_ema_heavy_v1.pine (EMA view 32). The forming week / month is
# rebuilt from each daily close. HTF["slope"] = the value of "EMA rising / falling = compared with this many bars ago" on your chart.
HTF = dict(tiring=False, slope=1, hold=2, chop={"W": 4, "M": 3}, tire_look=20, tire_quiet=5, days=3)
PINK_LOOKBACK = 3                               # closed daily candles checked (dedupe prevents repeats)
# The top-down plan table (Monthly and Weekly price + RSI), sent with the daily summary and pinned in the chat.
PLAN_NAMES = ["NAS100", "SPX", "DJ30", "RUSSELL2000", "GER40", "UK100", "NL25", "JPN225", "AUS200", "XAUUSD", "SILVER", "USOIL",
              "EURUSD", "GBPUSD", "BTCUSD", "ETHUSD"]
PLAN_SHORT = {"RUSSELL2000": "RTY"}
PLAN_PIVOT = 2                                  # a swing high / low = the highest / lowest of this many candles on each side
PINK_HOUR, PINK_TZ = 20, "Europe/Amsterdam"      # ONE summary a day: sent by the first run at/after this local time
DIGEST_HOUR_UTC = 6                 # daily "what's active" summary is sent by the first run at/after this UTC hour
HERE = os.path.dirname(os.path.abspath(__file__))
STATE_FILE = os.path.join(HERE, "scanner_state.json")
LOG_FILE = os.environ.get("ALERT_LOG", os.path.join(HERE, "alert_log.csv"))
STATUS = {0: "-", 1: "WATCH", 2: "ACTIVE", 3: "RETRY"}
DIGEST_ALIAS = {"RUSSELL2000": "RUSSELL2K"}   # keeps the daily-summary table narrow on a phone


# ---------------------------------------------------------------- indicators
def rma(s, n):
    return s.ewm(alpha=1.0 / n, adjust=False).mean()


def ema(s, n):
    return s.ewm(span=n, adjust=False).mean()


def indicators(df):
    o, h, l, c = df["Open"], df["High"], df["Low"], df["Close"]
    src = (o + h + l + c) / 4.0                      # OHLC4, same as the Pine default
    d = src.diff()
    up = rma(d.clip(lower=0), P["rsi_len"])
    dn = rma((-d).clip(lower=0), P["rsi_len"])
    rsi = 100 - 100 / (1 + up / dn)
    pc = c.shift()
    tr = pd.concat([h - l, (h - pc).abs(), (l - pc).abs()], axis=1).max(axis=1)
    return dict(
        o=o.values, h=h.values, l=l.values, c=c.values,
        rsi=rsi.values, rsima=ema(rsi, P["ma_len"]).values,
        emaf=ema(c, P["fast"]).values, emas=ema(c, P["slow"]).values,
        emam=ema(c, P["mid"]).values, atr=rma(tr, P["atr_len"]).values,
    )


def coil_events(d):
    """K events: the first bar of each squeeze. A squeeze bar needs ALL of: ATR in the lowest rank_max percent of the last
    rank_len bars, |EMA20-EMA200| <= gap_atr x ATR, RSI between rsi_lo and rsi_hi, |close-EMA200| <= near_atr x ATR.
    It is drawn once it has lasted min_bars bars, and not again for cool bars. Returns [(i, atr_rank, gap_atr, dist_atr, rsi)]."""
    c, atr, rl = d["c"], d["atr"], COIL["rank_len"]
    out, run, last = [], 0, -10 ** 9
    for i in range(len(c)):
        a = atr[i]
        if i < max(P["slow"], rl) or not (a > 0):
            run = 0
            continue
        rank = 100.0 * float(np.sum(atr[i - rl:i] <= a)) / rl      # Pine percentrank: share of the previous rl bars at or below today
        gap = abs(d["emaf"][i] - d["emas"][i]) / a
        dist = abs(c[i] - d["emas"][i]) / a
        rsi = d["rsi"][i]
        hit = (rank <= COIL["rank_max"] and gap <= COIL["gap_atr"] and COIL["rsi_lo"] <= rsi <= COIL["rsi_hi"]
               and dist <= COIL["near_atr"])
        run = run + 1 if hit else 0
        if run == COIL["min_bars"] and i - last > COIL["cool"]:
            out.append((i, rank, gap, dist, float(rsi)))
            last = i
    return out


def coil_message(name, tf, bar_time, rank, gap, dist, rsi, price):
    when = f"{bar_time:%Y-%m-%d %H:%M} UTC" if tf == "4H" else f"{bar_time:%Y-%m-%d}"
    return (f"🟦 {name} {tf} | K: the market is squeezed around EMA200, a bigger move may be near (direction unknown). (bar {when})\n"
            f"Price {fmt(price)} | ATR in the lowest {rank:.0f}% of the last {COIL['rank_len']} bars | EMA20-EMA200 gap {gap:.1f} ATR | RSI {rsi:.0f}\n"
            f"Nothing to trade yet: watch for B, E, B+D or a close beyond the recent range to see the direction.")


def conf_events(dd, events, final):
    """C events on one side (dd = long frame, or the mirrored frame for the short side). events, final = the output of track() for that side.
    A symptom is on at bar i when the tracker line is on the chart (state 2 at the end of the bar) or an E fired within the last `win` bars.
    C = the first CLOSE beyond the EMA100 by margin x ATR (candle in the trade direction) while a symptom is on; one per symptom episode.
    Returns [(i, stop, ema100, reason)]: stop = the protected line if it is on, else the lowest low of the last `win` bars (in this frame)."""
    c, o, l, atr = dd["c"], dd["o"], dd["l"], dd["atr"]
    n = len(c)
    e100 = ema(pd.Series(c), CONF["ema"]).values
    m, win = CONF["margin"], CONF["win"]
    e_bars = [i for i, ev, _, _ in events if ev == "E"]
    states, levels = final["states"], final["levels"]
    out, done, e_ptr, last_e = [], False, 0, -10 ** 9
    for i in range(n):
        while e_ptr < len(e_bars) and e_bars[e_ptr] <= i:
            last_e = e_bars[e_ptr]
            e_ptr += 1
        line_on = states[i] == 2
        sym = line_on or (i - last_e <= win)
        if not sym:
            done = False
            continue
        if i < max(P["slow"], 2) or done:
            continue
        if c[i] > e100[i] + m * atr[i] and c[i - 1] <= e100[i - 1] + m * atr[i - 1] and c[i] > o[i]:
            done = True
            stop = float(levels[i]) if line_on else float(np.min(l[max(0, i - win):i + 1]))
            out.append((i, stop, float(e100[i]), "line" if line_on else "E"))
    return out


def conf_message(name, tf, side, bar_time, price, ema100, ema200, atr, stop, reason="line"):
    when = f"{bar_time:%Y-%m-%d %H:%M} UTC" if tf == "4H" else f"{bar_time:%Y-%m-%d}"
    up = side == "long"
    sign = 1 if up else -1
    tgt = ema200 - sign * 0.5 * atr           # EMA200 -/+ 0.5 ATR
    room = (tgt - price) * sign
    risk = (price - stop) * sign
    rr = f"{room / risk:.1f}R from here" if risk > 0 and room > 0.05 * risk else "already reached or almost there"
    word = "above" if up else "below"
    sym = (f"the {'green' if up else 'red'} line is on the chart" if reason == "line" else f"an E fired in the last {CONF['win']} bars")
    return (f"{'🟩' if up else '🟥'} {name} {tf} {side.upper()} | C: confirmation, closed convincingly {word} EMA100 while {sym}. (bar {when})\n"
            f"Price {fmt(price)} | EMA100 {fmt(ema100)} | stop idea {fmt(stop)} | EMA200 target {fmt(tgt)} ({rr})\n"
            f"Meant as a confirmation for an E trade you already have (stay in). As a late new entry it tested no better than E.")


def break_events(d):
    """EMA100 breaks on the long frame. Returns [(i, direction, ema100)], direction +1 = broke up, -1 = broke down."""
    c, atr = d["c"], d["atr"]
    e100 = ema(pd.Series(c), BREAK["ema"]).values
    side, out = 0, []
    for i in range(P["slow"], len(c)):
        band = BREAK["margin"] * atr[i]
        new = 1 if c[i] > e100[i] + band else (-1 if c[i] < e100[i] - band else side)
        if new != side:
            if side != 0:
                out.append((i, new, float(e100[i])))
            side = new
    return out


def break_message(name, direction, bar_time, price, ema100, ema200, atr, line_on, e_recent):
    up = direction == 1
    gap = (ema200 - price) * direction
    if gap > 0.5 * atr:
        path = f"EMA200 ahead at {fmt(ema200)} ({gap / atr:.1f} ATR, {100 * gap / abs(price):.2f}% away)"
    elif gap > -0.5 * atr:
        path = f"EMA200 is right here at {fmt(ema200)}"
    else:
        path = f"EMA200 is already behind, at {fmt(ema200)}"
    sym = [t for t, on in ((f"{'green' if up else 'red'} line on the chart", line_on), (f"E in the last {CONF['win']} bars", e_recent)) if on]
    return (f"{'🟩' if up else '🟥'} {name} 4H | EMA100 broken {'UP' if up else 'DOWN'}: candle closed convincingly {'above' if up else 'below'} it. "
            f"(bar {bar_time:%Y-%m-%d %H:%M} UTC)\n"
            f"Price {fmt(price)} | EMA100 {fmt(ema100)}\n"
            f"{path}\n"
            f"{'Backed by: ' + ', '.join(sym) if sym else 'No E or line behind it.'}")


def mirror(d):
    """Short side = the long logic run on mirrored prices (price -> -price, RSI -> 100-RSI)."""
    return dict(
        o=-d["o"], h=-d["l"], l=-d["h"], c=-d["c"],
        rsi=100 - d["rsi"], rsima=100 - d["rsima"],
        emaf=-d["emaf"], emas=-d["emas"], emam=-d["emam"], atr=d["atr"],
    )


# ---------------------------------------------------------------- tracker (port of the Pine state machine)
def track(d, e_level=None, e_color=True, ext_level=None):
    """Returns (events, final). events: (bar_index, name, level, info). final: state at the last bar."""
    n = len(d["c"])
    ext_level = P["ext"] if ext_level is None else ext_level      # RSI extreme that arms E (mirrored data: 100 minus the real level)
    e_level = P["lvl1"] if e_level is None else e_level   # RSI level the E recovery must cross (mirrored data: 100 minus the real level)
    state = 0
    attempt = 0
    cur_low = cur_rsi_low = prev_low = prev_rsi_low = np.nan
    last_os = buy_bar = break_bar = 0
    divergence = False
    armed = False
    arm_bar = 0
    arm_low = np.nan
    above200 = False
    above_bar = 0
    ext_armed = False
    ext_bar = 0
    prev_cond = False
    events = []
    states = np.zeros(n, dtype=int)         # state at the END of each bar (2 = the green / red line is on the chart)
    levels = np.full(n, np.nan)             # the protected low / high at the end of each bar

    def info_at(i):
        """Risk, EMA200 room and the 0-5 quality score (same checklist as the Pine line colour)."""
        c = d["c"][i]
        risk = c - cur_low
        room = d["emas"][i] - c
        k = P["sustain"]
        sustained = i >= k - 1 and bool(np.min(d["c"][i - k + 1:i + 1] - d["emaf"][i - k + 1:i + 1]) > 0)
        score = (int(divergence) + int(cur_rsi_low <= P["os"] - 5) + int(sustained)
                 + int(d["rsi"][i] >= P["lvl2"]) + int(risk > 0 and room >= 2 * risk))
        return dict(
            price=float(c), score=score, rsi_low=float(cur_rsi_low), ema200=float(d["emas"][i]),
            risk_pct=float(risk / abs(c) * 100) if risk > 0 else np.nan,
            room_pct=float(room / abs(c) * 100),
            rr=float(room / risk) if risk > 0 else np.nan,
        )

    for i in range(n):
        o, h, l, c = d["o"][i], d["h"][i], d["l"][i], d["c"][i]
        rsi, rsima = d["rsi"][i], d["rsima"][i]
        emaf, emas, emam, atr = d["emaf"][i], d["emas"][i], d["emam"][i], d["atr"][i]
        rsi_prev = d["rsi"][i - 1] if i > 0 else np.nan

        oversold = rsi <= P["os"]
        cond = (rsi > P["lvl1"]) and ((not P["need_ma"]) or rsi > rsima) and ((not P["need_ema20"]) or c > emaf)
        buy_cross = cond and not prev_cond
        prev_cond = cond

        st = state
        new_watch = new_buy = False

        if st == 0 and oversold:
            state, attempt = 1, 1
            cur_low, cur_rsi_low = l, rsi
            last_os, divergence, new_watch = i, False, True
        elif st == 1:
            cur_low = min(cur_low, l)
            cur_rsi_low = min(cur_rsi_low, rsi)
            if oversold:
                last_os = i
            if buy_cross:
                state, buy_bar, new_buy = 2, i, True
            elif i - last_os > P["watch_bars"]:
                state = 0
        elif st == 2:
            brk = (c < cur_low) if P["break_on_close"] else (l < cur_low)
            if brk:
                events.append((i, "FAIL", cur_low, None))
                state = 0 if attempt >= P["max_attempts"] else 3
                attempt += 1
                prev_low, prev_rsi_low = cur_low, cur_rsi_low
                cur_low, cur_rsi_low = l, rsi
                break_bar = i
            else:
                if h >= emas:
                    events.append((i, "TARGET", emas, None))
                    state = 0
                elif i - buy_bar > 150:
                    state = 0
        elif st == 3:
            cur_low = min(cur_low, l)
            cur_rsi_low = min(cur_rsi_low, rsi)
            if buy_cross:
                state, buy_bar, new_buy = 2, i, True
                divergence = (cur_low < prev_low) and (cur_rsi_low > prev_rsi_low)
            elif i - break_bar > P["fail_expiry"]:
                state = 0

        # Stage 2: only armed after a qualifying buy
        if new_buy and ((not P["only_bd"]) or (attempt >= 2 and divergence)):
            armed, arm_bar, arm_low, above200 = True, i, cur_low, False
        if armed and not P["keep_on_fail"] and c < arm_low:
            armed = False
        if armed and i - arm_bar > P["arm_bars"]:
            armed = False
        if armed and not above200 and c > emas and c > emam:
            above200, above_bar = True, i
        if armed and above200 and c < emas:
            above200 = False
        s2_now = (armed and above200 and i > above_bar and l <= emas + atr * P["sup_tol_mult"]
                  and c > emas and ((not P["sup_bull"]) or c > o))
        if s2_now:
            armed, above200 = False, False

        # Extreme + recovery
        if rsi <= ext_level:
            ext_armed, ext_bar = True, i
        ready = ext_armed and (rsi > e_level and rsi_prev <= e_level)
        if ready or i - ext_bar > P["ext_window"]:
            ext_armed = False

        if new_watch:
            events.append((i, "WATCH", cur_low, None))
        if new_buy:
            if attempt >= 2 and divergence:
                events.append((i, "B+D", cur_low, info_at(i)))
            elif attempt >= 2:
                events.append((i, "B2", cur_low, info_at(i)))
            else:
                events.append((i, "B", cur_low, info_at(i)))
        if s2_now:
            events.append((i, "S", np.nan, None))
        if ready and (not e_color or c > o):        # E candle must close in the trade direction (green for a buy)
            events.append((i, "E", np.nan, None))
        states[i] = state
        levels[i] = cur_low

    final = dict(state=state, level=cur_low, attempt=attempt, divergence=divergence, states=states, levels=levels,
                 info=info_at(n - 1) if (state == 2 and n) else None)
    return events, final


# ---------------------------------------------------------------- data
def to_4h(df, continuous, anchor_hour):
    df = df[["Open", "High", "Low", "Close"]].dropna()
    agg = {"Open": "first", "High": "max", "Low": "min", "Close": "last"}
    if continuous:
        df = df.copy()
        df.index = df.index.tz_convert("UTC")
        out = df.resample("4h", offset=pd.Timedelta(hours=anchor_hour)).agg(agg).dropna()
        out["start"] = out.index
        return out
    # session markets: 4H buckets counted from each day's first bar
    day = pd.Series(df.index.date, index=df.index)
    first = pd.Series(df.index, index=df.index).groupby(day).transform("min")
    k = (df.index - first) // pd.Timedelta(hours=4)
    g = df.groupby([day.values, k.values])
    out = g.agg(agg)
    out["start"] = g.apply(lambda x: x.index.min())
    out = out.sort_values("start")
    out.index = pd.DatetimeIndex(out["start"])
    return out


def load_4h(symbol, name, continuous=False):
    raw = yf.Ticker(symbol).history(period="730d", interval="1h", auto_adjust=False)
    if raw is None or raw.empty:
        return None
    bars = to_4h(raw, continuous or name in CONTINUOUS or name in CRYPTO, 0 if name in CRYPTO else FX_ANCHOR_HOUR_UTC)
    now = datetime.now(timezone.utc)
    start_utc = pd.DatetimeIndex(bars["start"]).tz_convert("UTC")
    closed = start_utc + pd.Timedelta(hours=4) <= now
    return bars[closed]


def load_fast(symbol):
    raw = yf.Ticker(symbol).history(period="30d", interval=f"{FAST_MIN}m", auto_adjust=False)
    if raw is None or raw.empty:
        return None
    bars = raw[["Open", "High", "Low", "Close"]].dropna().copy()
    idx = pd.DatetimeIndex(bars.index)
    if idx.tz is None:
        idx = idx.tz_localize("UTC")
    idx = idx.tz_convert("UTC")
    bars.index = idx
    bars["start"] = idx
    return bars[idx + pd.Timedelta(minutes=FAST_MIN) <= pd.Timestamp.now(tz="UTC")]   # drop the bar still forming


def load_bars(symbol, name, tf):
    if tf == "4H":
        return load_4h(symbol, name)
    if tf == FAST_TF:
        return load_fast(FAST_SYMBOL.get(name, symbol))
    interval, period = ("1d", "10y") if tf == "D" else ("1wk", "max")
    raw = yf.Ticker(symbol).history(period=period, interval=interval, auto_adjust=False)
    if raw is None or raw.empty:
        return None
    bars = raw[["Open", "High", "Low", "Close"]].dropna().copy()
    idx = pd.DatetimeIndex(bars.index)
    if idx.tz is None:
        idx = idx.tz_localize("UTC")
    bars.index = idx
    bars["start"] = idx
    span = pd.Timedelta(days=1) if tf == "D" else pd.Timedelta(days=7 if name in CRYPTO else 5)   # weekly bar closed from Saturday 00:00 (crypto: next Monday)
    closed = (idx + span) <= pd.Timestamp.now(tz="UTC")
    return bars[closed]


# ---------------------------------------------------------------- telegram, state, log
def send_telegram(text, as_html=False):
    token, chat = os.environ.get("TELEGRAM_BOT_TOKEN"), os.environ.get("TELEGRAM_CHAT_ID")
    if not token or not chat:
        raise SystemExit("Set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID environment variables (or use --dry-run).")
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    fields = {"chat_id": chat, "text": text}
    if as_html:
        fields["parse_mode"] = "HTML"
    data = urllib.parse.urlencode(fields).encode()
    with urllib.request.urlopen(urllib.request.Request(url, data=data), timeout=20) as r:
        body = r.read()
    try:
        return json.loads(body)["result"]["message_id"]
    except (ValueError, KeyError, TypeError):
        return None


def load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_state(s):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(s, f, indent=1)


LOG_FIELDS = ["sent_utc", "ticker", "timeframe", "side", "event", "bar_time_utc", "price", "line_level",
              "risk_pct", "ema200_room_pct", "reward_risk", "score", "same_side_status"]


def append_log(row):
    try:
        new = not os.path.exists(LOG_FILE)
        with open(LOG_FILE, "a", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=LOG_FIELDS)
            if new:
                w.writeheader()
            w.writerow(row)
    except Exception as e:
        print(f"(could not write alert log: {e})")


def fmt(v):
    return f"{v:.6g}"


def ok(v):
    return v is not None and v == v      # not None and not NaN


def mtf_text(status):
    inplay = sum(1 for v in status.values() if v in ("WATCH", "ACTIVE"))
    parts = " · ".join(f"{tf} {status[tf]}" for tf in TIMEFRAMES if tf in status)
    return f"Same side: {parts} ({inplay}/{len(status)} in play)"


def message(name, tf, side, ev, level, bar_time, info=None, mtf=None):
    long_ = side == "long"
    lv = fmt(level) if level == level else ""      # level == level is False for NaN
    if long_:
        dot = {"S": "🟢", "B+D": "🟢", "B": "🟢", "B2": "🟢", "E": "🟠", "WATCH": "🟡", "FAIL": "🚨", "TARGET": "🎯"}[ev]
        text = {
            "B+D": f"B+D: buy signal with bullish RSI divergence. Support line (protected low) at {lv}",
            "B": f"B: first buy. Support line (protected low) starts at {lv}",
            "B2": f"B2: retry buy, no divergence. Support line (protected low) at {lv}",
            "S": "S: broke above EMA200, retest held as support",
            "E": f"E: RSI hit the extreme low and is back above {E_CROSS.get(tf, P['lvl1']):g}, be ready",
            "WATCH": "WATCH: RSI oversold, start watching",
            "FAIL": f"Support line {lv} BROKEN (close below it): setup failed, possible SELL to check",
            "TARGET": f"Price reached EMA200 ({lv}): pull-up target hit, support line ends",
        }[ev]
    else:
        dot = {"S": "🔴", "B+D": "🔴", "B": "🔴", "B2": "🔴", "E": "🟠", "WATCH": "🟡", "FAIL": "🚨", "TARGET": "🎯"}[ev]
        text = {
            "B+D": f"S+D: sell signal with bearish RSI divergence. Resistance line (protected high) at {lv}",
            "B": f"S: first sell. Resistance line (protected high) starts at {lv}",
            "B2": f"S2: retry sell, no divergence. Resistance line (protected high) at {lv}",
            "S": "R: broke below EMA200, retest held as resistance",
            "E": f"E: RSI hit the extreme high and is back below {100 - E_CROSS.get(tf, P['lvl1']):g}, be ready",
            "WATCH": "WATCH: RSI overbought, start watching",
            "FAIL": f"Resistance line {lv} BROKEN (close above it): setup failed, possible BUY to check",
            "TARGET": f"Price reached EMA200 ({lv}): drop target hit, resistance line ends",
        }[ev]
    when = f"{bar_time:%Y-%m-%d %H:%M} UTC" if tf in ("4H", FAST_TF) else f"{bar_time:%Y-%m-%d}"
    out = f"{dot} {name} {tf} | {text}. (bar {when})"
    extras = []
    if info and ev in ("B", "B2", "B+D"):
        bits = []
        if ok(info["risk_pct"]):
            bits.append(f"Risk to line {info['risk_pct']:.1f}%")
        if info["room_pct"] > 0:
            room = f"EMA200 {info['room_pct']:.1f}% away"
            if ok(info["rr"]):
                room += f" ({info['rr']:.1f}R)"
            bits.append(room)
        else:
            bits.append("price already beyond EMA200")
        bits.append(f"Score {info['score']}/5")
        extras.append(" | ".join(bits))
        tgt = fmt(info["ema200"] if long_ else -info["ema200"])
        what = "Support" if long_ else "Resistance"
        extras.append(f"Plan: {'buy' if long_ else 'sell'} now, trail to EMA200 ≈ {tgt}; "
                      f"setup fails if a bar closes {'below' if long_ else 'above'} the {what.lower()} line {lv}")
    if mtf and ev in ("B", "B2", "B+D", "S", "E"):
        extras.append(mtf_text(mtf))
    return out + ("\n" + "\n".join(extras) if extras else "")


def break_plan(events, dd, i, sign, side):
    """Extra lines for a FAIL alert: the opposite-direction trade idea after the protected line broke.
    Entry = the breaking close, stop = highest high (lowest low for shorts) since the line started."""
    origin = next(((j, ev) for j, ev, _, _ in reversed(events) if j < i and ev in ("B", "B2", "B+D")), None)
    if origin is None:
        return ""
    j0, ev0 = origin
    entry, stop = float(dd["c"][i]), float(np.max(dd["h"][j0:i + 1]))
    r = stop - entry
    if r <= 0:
        return ""
    names = {"B+D": "B+D" if side == "long" else "S+D", "B": "B" if side == "long" else "S", "B2": "B2" if side == "long" else "S2"}
    trade = "SELL" if side == "long" else "BUY"
    return (f"\nBroken line came from the {names[ev0]} signal. Check the chart for a {trade}:\n"
            f"{trade} idea: entry about {fmt(sign * entry)} (this close) | stop {fmt(sign * stop)} "
            f"({r / abs(entry) * 100:.2f}% away, {'highest high' if side == 'long' else 'lowest low'} since the line started) | "
            f"1R {fmt(sign * (entry - r))} | 2R {fmt(sign * (entry - 2 * r))}\n"
            f"Be careful: in past data about 6 in 10 breaks close back across the line within a few bars, "
            f"and only about 1 in 6 run another 1R. Wait for follow-through before acting.")


def digest_table(rows):
    """Fixed-width table that fits a phone screen (about 38 characters per row)."""
    out = [f"{'Ticker':<10}{'TF':<3}{'Line':>9}{'Risk%':>6}{'EMA%':>6}{'Sc':>3}"]
    for a in rows:
        inf = a["info"]
        risk = f"{inf['risk_pct']:.1f}" if inf and ok(inf["risk_pct"]) else "-"
        room = f"{inf['room_pct']:.1f}" if inf and inf["room_pct"] > 0 else ("pass" if inf else "-")
        score = str(inf["score"]) if inf else "-"
        out.append(f"{DIGEST_ALIAS.get(a['name'], a['name']):<10}{a['tf']:<3}{fmt(a['level']):>9}{risk:>6}{room:>6}{score:>3}")
    return "<pre>" + html.escape("\n".join(out)) + "</pre>"


def build_digest(active, watching, today, paper_line=None):
    """Returns a list of HTML messages (one per section, so none gets too long)."""
    order = {tf: k for k, tf in enumerate(TIMEFRAMES)}
    legend = "<i>Risk% = distance to the line, EMA% = distance to EMA200 (pass = already beyond), Sc = score out of 5</i>"
    msgs = [f"📋 <b>Daily summary {today:%Y-%m-%d}</b> (UTC)\n{legend}"]
    for side, title, dot in (("long", "Support lines active", "🟢"), ("short", "Resistance lines active", "🔴")):
        rows = [a for a in active if a["side"] == side]
        rows.sort(key=lambda a: (-(a["info"]["score"] if a["info"] else 0), order[a["tf"]], a["name"]))
        body = digest_table(rows) if rows else "none"
        msgs.append(f"{dot} <b>{title} ({len(rows)})</b>\n{body}")
    msgs.append(f"👀 <b>Watching</b> (RSI stretched, no signal yet): {watching['long']} oversold · {watching['short']} overbought")
    if paper_line:
        msgs.append(paper_line)
    return msgs


def send_digest(msgs, dry_run):
    for m in msgs:
        print(m)
        if not dry_run:
            send_telegram(m, as_html=True)


# ---------------------------------------------------------------- paper trading (E on FAST_TF, --fast)
# Rule: enter at the close of the E bar; stop = protected low/high (a bar CLOSING beyond it = fail);
# target = EMA200 at entry. If it fails, a paper reversal is opened at the failing close
# (stop = extreme of the failed trade) and tracked with three exits: 1R, 2R, close back across EMA20.
PAPER_FILE = os.environ.get("PAPER_LEDGER", "paper_trades.json")
PAPER_CSV = os.environ.get("PAPER_CSV", "paper_trades.csv")
PAPER_MAX_BARS = 50 * 60 // FAST_MIN     # main trade is closed at market after 50 hours
PAPER_REV_BARS = 100 * 60 // FAST_MIN     # reversal tracked for 100 hours
SECOND_WATCH_BARS = 600     # after a trade has reached its target, keep watching its protected low for this many bars (150 h)
SECOND_MAX_BARS = 400       # the second-chance trade is followed for 100 h
PAPER_REQUIRE_COLOR = True     # the E candle must close in the trade direction, otherwise no paper trade
REV_MODES = ("1R", "2R", "ema20")
PAPER_FIELDS = ["id", "tf", "ticker", "side", "entry_time_utc", "entry", "stop", "target", "status", "exit", "r", "second_time", "second_status", "second_r",
                "rev_entry", "rev_stop", "rev_r_1R", "rev_r_2R", "rev_r_ema20"]


def paper_load():
    try:
        with open(PAPER_FILE, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def paper_save(led):
    with open(PAPER_FILE, "w", encoding="utf-8") as f:
        json.dump(led, f, indent=1)
    with open(PAPER_CSV, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=PAPER_FIELDS)
        w.writeheader()
        for r in sorted(led.values(), key=lambda x: x["entry_time"]):
            rev = r.get("rev") or {}
            rr = rev.get("r") or {}
            w.writerow(dict(id=r["id"], tf=r.get("tf", "5M"), ticker=r["name"], side=r["side"], entry_time_utc=r["entry_time"],
                            entry=r["entry"], stop=r["stop"], target=r["target"], status=r["status"],
                            exit=r.get("exit") if r.get("exit") is not None else "",
                            r=f"{r['r']:.2f}" if r.get("r") is not None else "",
                            second_time=(r.get("second") or {}).get("time", ""), second_status=(r.get("second") or {}).get("status", ""),
                            second_r=(f"{r['second']['r']:.2f}" if (r.get("second") or {}).get("r") is not None else ""),
                            rev_entry=rev.get("entry", ""), rev_stop=rev.get("stop", ""),
                            **{f"rev_r_{m}": (f"{rr[m]:.2f}" if rr.get(m) is not None else "") for m in REV_MODES}))


def stop_room(name):
    return FX_STOP_ROOM_ATR if name in FX else 0.0


def paper_plan(dd, i, room_atr=0.0, ext_level=None):
    """Entry/stop/target in the (possibly mirrored) series, or None when there is no valid trade."""
    ext = [k for k in range(max(0, i - P["ext_window"] - 1), i + 1) if dd["rsi"][k] <= (P["ext"] if ext_level is None else ext_level)]   # E can fire one bar after the window ends
    if not ext:
        return None
    stop = float(np.min(dd["l"][ext[-1]:i + 1])) - room_atr * float(dd["atr"][i])
    entry, target = float(dd["c"][i]), float(dd["emas"][i])
    if entry - stop <= 0 or target - entry <= 0:
        return None
    return dict(entry=entry, stop=stop, target=target)


def paper_sim(dd, i, plan):
    """Replay the trade on the closed bars after i. Works in the long direction of the (mirrored) series."""
    c, h, l, emas, emaf = dd["c"], dd["h"], dd["l"], dd["emas"], dd["emaf"]
    n = len(c)
    entry, stop = plan["entry"], plan["stop"]
    risk = entry - stop
    out = dict(status="open", exit=None, r=None, rev=None)
    end = min(n, i + PAPER_MAX_BARS + 1)
    fail_j = None
    for j in range(i + 1, end):
        if c[j] < stop:
            out.update(status="fail", exit=float(c[j]), r=float((c[j] - entry) / risk), j=j)
            fail_j = j
            break
        if h[j] >= emas[j]:
            out.update(status="target", exit=float(emas[j]), r=float((emas[j] - entry) / risk), j=j)
            break
    else:
        if end - 1 - i >= PAPER_MAX_BARS:
            out.update(status="timeout", exit=float(c[end - 1]), r=float((c[end - 1] - entry) / risk), j=end - 1)
    if fail_j is not None:
        e2, s2 = float(c[fail_j]), float(np.max(h[i:fail_j + 1]))
        r2 = s2 - e2
        if r2 > 0:
            rev = dict(entry=e2, stop=s2, r={})
            end2 = min(n, fail_j + PAPER_REV_BARS + 1)
            for m in REV_MODES:
                val = None
                for j in range(fail_j + 1, end2):
                    if h[j] >= s2:
                        val = -1.0
                    elif m == "1R" and l[j] <= e2 - r2:
                        val = 1.0
                    elif m == "2R" and l[j] <= e2 - 2 * r2:
                        val = 2.0
                    elif m == "ema20" and c[j] > emaf[j]:
                        val = float((e2 - c[j]) / r2)
                    if val is not None:
                        break
                if val is None and end2 - 1 - fail_j >= PAPER_REV_BARS:
                    val = float((e2 - c[end2 - 1]) / r2)
                rev["r"][m] = val
            out["rev"] = rev
    return out


def paper_plan_text(name, side, plan, sign):
    risk, reward = plan["entry"] - plan["stop"], plan["target"] - plan["entry"]
    opp = "SHORT" if side == "long" else "LONG"
    return (f"\n📝 PAPER TRADE {side.upper()} {name} {FAST_TF}\n"
            f"Entry {fmt(sign * plan['entry'])} (close of the E bar) | Stop {fmt(sign * plan['stop'])} "
            f"(a bar closing beyond it = fail) | Target EMA200 {fmt(sign * plan['target'])}\n"
            f"Risk {risk:.2f} pts ({risk / abs(plan['entry']) * 100:.2f}%) | Reward {reward / risk:.1f}R\n"
            f"If it fails: paper reversal {opp} at the failing close.")


def paper_register(led, name, side, dd, times, i, sign):
    """Adds the trade to the ledger the first time its E bar is seen. Returns the text to append to the alert."""
    plan = paper_plan(dd, i, stop_room(name), EXT_LEVEL.get(FAST_TF))
    if plan is None:
        return "\nNo paper trade: no valid stop, or price is already beyond EMA200."
    if PAPER_REQUIRE_COLOR and not dd["c"][i] > dd["o"][i]:
        return "\nNo paper trade: the E candle closed against the trade direction (colour rule)."
    rid = f"{name}|{side}|{times[i].isoformat()}"
    if rid not in led:
        led[rid] = dict(id=rid, tf=FAST_TF, name=name, side=side, entry_time=times[i].isoformat(),
                        entry=sign * plan["entry"], stop=sign * plan["stop"], target=sign * plan["target"],
                        status="open", exit=None, r=None, rev=None, notified=dict(main=False, rev=False))
    return paper_plan_text(name, side, plan, sign)


def paper_second_chance(rec, dd, times, i, plan, jt, sign, name, side, opp):
    """After the main trade finished WITHOUT being stopped (target or time limit), keep watching its protected low.
    The first bar that closes beyond it opens a second-chance trade in the other direction: stop = the extreme reached since
    the E bar, target 2R, followed for SECOND_MAX_BARS. Returns Telegram messages."""
    c, h, l = dd["c"], dd["h"], dd["l"]
    n = len(c)
    msgs = []
    sec = rec.get("second")
    if sec is None:
        jb = next((k for k in range(jt + 1, min(n, i + 1 + SECOND_WATCH_BARS)) if c[k] < plan["stop"]), None)
        if jb is None:
            if n >= i + 1 + SECOND_WATCH_BARS:
                rec["second_done"] = True                      # watch window over, nothing happened
            return msgs
        e2, s2 = float(c[jb]), float(np.max(h[i:jb + 1]))
        r2 = s2 - e2
        if r2 <= 0:
            rec["second_done"] = True
            return msgs
        sec = rec["second"] = dict(time=times[jb].isoformat(), entry=sign * e2, stop=sign * s2, target=sign * (e2 - 2 * r2), status="open", r=None)
        msgs.append(f"🔁 SECOND CHANCE {opp} {name}: the protected low {fmt(rec['stop'])} of the earlier {side.upper()} trade has now broken "
                    f"(a bar closed at {fmt(sign * e2)}), after that trade had already finished. Idea: {opp} at about {fmt(sign * e2)}, "
                    f"stop {fmt(sign * s2)}, target {fmt(sign * (e2 - 2 * r2))} (2R). A test idea: wait for follow-through.")
    if sec["status"] == "open":
        try:
            jb = times.get_loc(pd.Timestamp(sec["time"]))
        except KeyError:
            return msgs
        e2, s2 = sign * sec["entry"], sign * sec["stop"]
        r2, t2 = s2 - e2, sign * sec["target"]
        end = min(n, jb + 1 + SECOND_MAX_BARS)
        val = None
        for m in range(jb + 1, end):
            if h[m] >= s2:
                val = -1.0
            elif l[m] <= t2:
                val = 2.0
            if val is not None:
                break
        if val is None and end - 1 - jb >= SECOND_MAX_BARS:
            val = float((e2 - c[end - 1]) / r2)
        if val is not None:
            sec["status"], sec["r"] = ("target" if val >= 2 else "stop" if val <= -1 else "timeout"), val
            rec["second_done"] = True
            msgs.append(f"{'🎯' if val > 0 else '❌'} Second-chance {opp} {name} {sec['status']}: {val:+.2f}R")
    return msgs


def paper_update(led, name, side, dd, times):
    """Re-simulate this ticker/side's unfinished trades on the latest bars. Returns Telegram messages."""
    sign = 1 if side == "long" else -1
    opp = "SHORT" if side == "long" else "LONG"
    msgs = []
    for rec in led.values():
        if rec["name"] != name or rec["side"] != side or rec.get("tf", "5M") != FAST_TF:
            continue   # trades logged on the old 5M timeframe are left as they were
        second_pending = rec["status"] in ("target", "timeout") and not rec.get("second_done")
        if rec["status"] != "open" and rec["notified"]["main"] and (rec["rev"] is None or rec["notified"]["rev"]) and not second_pending:
            continue
        try:
            i = times.get_loc(pd.Timestamp(rec["entry_time"]))
        except KeyError:
            continue
        plan = dict(entry=sign * rec["entry"], stop=sign * rec["stop"], target=sign * rec["target"])
        sim = paper_sim(dd, i, plan)
        rec["status"], rec["exit"], rec["r"] = sim["status"], (sign * sim["exit"] if sim["exit"] is not None else None), sim["r"]
        if sim["rev"]:
            rec["rev"] = dict(entry=sign * sim["rev"]["entry"], stop=sign * sim["rev"]["stop"], r=sim["rev"]["r"])
        if rec["status"] != "open" and not rec["notified"]["main"]:
            rec["notified"]["main"] = True
            tag = f"PAPER {name} {side.upper()}"
            if rec["status"] == "target":
                msgs.append(f"✅ {tag} reached EMA200 at {fmt(rec['exit'])}: {rec['r']:+.2f}R")
            elif rec["status"] == "fail":
                txt = f"❌ {tag} failed (a bar closed beyond {fmt(rec['stop'])}) at {fmt(rec['exit'])}: {rec['r']:+.2f}R"
                if rec["rev"]:
                    txt += (f"\n🔁 Paper reversal {opp} opened at {fmt(rec['rev']['entry'])}, "
                            f"stop {fmt(rec['rev']['stop'])} (1R / 2R / EMA20 exits tracked)")
                msgs.append(txt)
            else:
                msgs.append(f"⌛ {tag} closed at market after {PAPER_MAX_BARS * FAST_MIN // 60}h at {fmt(rec['exit'])}: {rec['r']:+.2f}R")
        if rec["status"] in ("target", "timeout") and sim.get("j") is not None:
            msgs += paper_second_chance(rec, dd, times, i, plan, sim["j"], sign, name, side, opp)
        rv = rec["rev"]
        if rv and not rec["notified"]["rev"] and all(rv["r"].get(m) is not None for m in REV_MODES):
            rec["notified"]["rev"] = True
            msgs.append(f"🔁 PAPER reversal {opp} {name} closed: 1R exit {rv['r']['1R']:+.2f}R | "
                        f"2R exit {rv['r']['2R']:+.2f}R | EMA20 exit {rv['r']['ema20']:+.2f}R")
    return msgs


def paper_stats(led):
    """One or two lines for the daily summary, or None when there is nothing yet."""
    led = {k: r for k, r in led.items() if r.get("tf", "5M") == FAST_TF}
    done = [r for r in led.values() if r["status"] in ("target", "fail", "timeout") and r.get("r") is not None]
    opn = sum(1 for r in led.values() if r["status"] == "open")
    if not done and not opn:
        return None
    line = f"📝 <b>Paper trades ({FAST_TF} E)</b>: {len(done)} closed, {opn} open"
    if done:
        rs = [r["r"] for r in done]
        line += f" | win {sum(x > 0 for x in rs) / len(rs) * 100:.0f}% | avg {sum(rs) / len(rs):+.2f}R | total {sum(rs):+.1f}R"
    seconds = [r["second"]["r"] for r in led.values() if (r.get("second") or {}).get("r") is not None]
    if seconds:
        line += f"\n🔁 Second-chance trades ({len(seconds)}): avg {sum(seconds) / len(seconds):+.2f}R, total {sum(seconds):+.1f}R"
    revs = [r["rev"]["r"] for r in done if r.get("rev") and all(r["rev"]["r"].get(m) is not None for m in REV_MODES)]
    if revs:
        line += f"\n🔁 Reversals ({len(revs)}): " + " | ".join(
            f"{m} {sum(x[m] for x in revs) / len(revs):+.2f}R avg" for m in REV_MODES)
    return line


# ---------------------------------------------------------------- pink marks (Daily)
def pink_events(d):
    """Starts of a pink patch. Returns [(i, kind)]: kind "heavy" = EMA20 rising but RSI below its MA and no new high lately;
    "lifting" = the mirror image while EMA20 is falling. Same rule as the band in rsi_ema_heavy_v1.pine."""
    e, r, m, h, l = d["emaf"], d["rsi"], d["rsima"], d["h"], d["l"]
    look, quiet, slope = PINK["look"], PINK["quiet"], PINK["slope"]
    out, last = [], {"heavy": -10 ** 9, "lifting": -10 ** 9}
    for i in range(max(look, slope), len(e)):
        since_high = int(np.argmax(h[i - look + 1:i + 1][::-1]))
        since_low = int(np.argmin(l[i - look + 1:i + 1][::-1]))
        on = dict(heavy=e[i] > e[i - slope] and r[i] < m[i] and since_high >= quiet,
                  lifting=e[i] < e[i - slope] and r[i] > m[i] and since_low >= quiet)
        for kind, hit in on.items():
            if hit:
                if i - last[kind] > PINK["gap"]:
                    out.append((i, kind))
                last[kind] = i
    return out


def div_events(d):
    """D marks. Returns [(i, kind)], kind "bottom" or "top". Bottom: RSI was <= ext at a major low within `look` bars, EMA20 has since made
    a lower value, and only now (at least `gap` bars later) price closes back above EMA20. Top = the mirror image."""
    out = []
    look, gap, major = DIV["look"], DIV["gap"], DIV["major"]
    for kind, dd in (("bottom", d), ("top", mirror(d))):
        r, e, l, c = dd["rsi"], dd["emaf"], dd["l"], dd["c"]
        used = -1
        for i in range(max(P["slow"], look + major), len(c)):
            if not (c[i] > e[i] and c[i - 1] <= e[i - 1]):
                continue
            a = i - look + 1 + int(np.argmin(r[i - look + 1:i + 1]))     # bar of the RSI extreme
            if a == used or r[a] > DIV["ext"] or i - a < gap:
                continue
            if np.min(l[a - 4:min(a + 5, i + 1)]) > np.min(l[a - major + 1:a + 1]):     # not a major low / high
                continue
            if np.min(e[a + 1:i + 1]) < e[a]:
                used = a
                out.append((i, kind))
    return sorted(out)


def colour_events(d):
    """EMA20 colour changes (green = higher than 3 candles ago, orange = lower). Returns [(i, kind)], kind "green" or "orange"."""
    e, s = d["emaf"], PINK["slope"]
    out, last = [], 0
    for i in range(P["slow"], len(e)):
        now = 1 if e[i] > e[i - s] else (-1 if e[i] < e[i - s] else last)
        if now != last and last != 0:
            out.append((i, "green" if now == 1 else "orange"))
        last = now
    return out



def load_month_bars(symbol):
    raw = yf.Ticker(symbol).history(period="max", interval="1mo", auto_adjust=False)
    if raw is None or raw.empty:
        return None
    bars = raw[["Open", "High", "Low", "Close"]].dropna().copy()
    idx = pd.DatetimeIndex(bars.index)
    if idx.tz is None:
        idx = idx.tz_localize("UTC")
    bars.index = idx
    bars["start"] = idx
    return bars[(idx + pd.DateOffset(months=1)) <= pd.Timestamp.now(tz="UTC")]       # closed months only


def htf_signals(dbars, hbars, tf):
    """Weekly / monthly EMA20 colour changes read on the daily bars. Returns (events, state, tiring).
    events: [(day, direction, turn_from_start, forming)] direction 1 = turning GREEN, 0 = turning ORANGE. Same logic as the Pine script:
    the forming week / month = alpha * today's close + (1 - alpha) * last closed EMA; a turn must hold HTF['hold'] daily closes; a turn within
    HTF['chop'][tf] weeks / months of the previous one is a range (no event)."""
    slope, hold = HTF["slope"], HTF["hold"]
    alpha = 2.0 / 21.0
    hidx = pd.DatetimeIndex(hbars.index).tz_convert("UTC")
    e = ema(pd.Series(hbars["Close"].values), 20).values
    n = len(e)
    rs = [1 if (j >= slope and e[j] > e[j - slope]) else 0 for j in range(n)]
    span = pd.Timedelta(days=7) if tf == "W" else pd.DateOffset(months=1)
    chop_len = pd.Timedelta(weeks=HTF["chop"][tf]) if tf == "W" else pd.Timedelta(days=30.4375 * HTF["chop"][tf])
    didx = pd.DatetimeIndex(dbars.index).tz_convert("UTC")
    closes = dbars["Close"].values
    forming_from = hidx[-1] + span
    events, run, prevflip, prev_j = [], 0, False, None
    range_flag = False
    made = False
    last_t = last_t_prev = None
    open_event = False
    dir_l, since_l, since_prev, since_bar = 0, None, None, None
    start = max(0, len(didx) - 1500)
    for k in range(start, len(didx)):
        t, c = didx[k], closes[k]
        pos = hidx.searchsorted(t, side="right") - 1
        if pos < 0:
            continue
        j = n if t >= forming_from else pos
        if j - slope < 0 or j - 1 < 0:
            continue
        rsN = 1 if alpha * c + (1 - alpha) * e[j - 1] > e[j - slope] else 0
        raw = rsN != rs[j - 1]
        new_bar = j != prev_j
        run = run + 1 if raw else 0
        flip = raw and run >= hold
        begin = flip and (not prevflip or new_bar)
        if new_bar and open_event:
            events[-1]["forming"] = False                      # the week / month closed with the turn still on
            open_event = False
        if prevflip and not flip and not new_bar and open_event:
            events.pop()                                       # the line turned back before the close: no mark
            last_t = last_t_prev
            open_event = False
        chop = HTF["chop"][tf] > 0 and last_t is not None and (t - last_t) < chop_len
        if new_bar:
            # the closed week / month changed colour but the turn never held `hold` closes live: it is found at the close
            if not made and prev_j is not None and j - 2 >= 0 and rs[j - 1] != rs[j - 2]:
                if chop:
                    last_t = t
                else:
                    events.append(dict(day=dbars.index[k], dir=rs[j - 1], visual=hbars.index[j - 2], forming=False, late=True))
                    last_t_prev, last_t = last_t, t
                    chop = True            # a turn found now counts as the latest one
            made = False
        if begin:
            made = True
            if not chop:
                events.append(dict(day=dbars.index[k], dir=rsN, visual=hbars.index[j - 1], forming=True))
                last_t_prev, last_t = last_t, t
                open_event = True
            else:
                last_t = t
            range_flag = chop
        # colour now and since when (the forming week / month counts)
        dN = 1 if rsN == 1 else -1
        if dN != dir_l:
            if dir_l != 0:
                if since_bar == j:
                    since_l, since_bar = since_prev, None
                else:
                    since_prev, since_l, since_bar = since_l, hbars.index[j - 1], j
            dir_l = dN
        prevflip, prev_j = flip, j
    state = dict(dir=dir_l, since=since_l, forming=prevflip, range=bool(range_flag and last_t is not None and (didx[-1] - last_t) < chop_len))
    # TIRING on the closed weekly / monthly bars
    hd = indicators(hbars)
    look, quiet = HTF["tire_look"], HTF["tire_quiet"]
    tir = []
    prev_td = 0
    for j in range(max(look, slope), n):
        sh = int(np.argmax(hd["h"][j - look + 1:j + 1][::-1])); sl = int(np.argmin(hd["l"][j - look + 1:j + 1][::-1]))
        rising = hd["emaf"][j] > hd["emaf"][j - slope]; falling = hd["emaf"][j] < hd["emaf"][j - slope]
        td = 1 if (rising and hd["rsi"][j] < hd["rsima"][j] and sh >= quiet) else (-1 if (falling and hd["rsi"][j] > hd["rsima"][j] and sl >= quiet) else 0)
        if td != 0 and td != prev_td:
            tir.append(dict(bar=hbars.index[j], td=td, last=(j == n - 1)))
        prev_td = td
    return events, state, tir


def plan_read(dbars, hbars, tf):
    """(price reading, RSI side) on the weekly / monthly chart, the forming candle included.
    price: 1 = higher highs and higher lows, -1 = lower highs and lower lows, 0 = sideways / not clear. A close through the last
    swing high (with a higher low) also counts as up, and the mirror as down. RSI: 1 = above its 14 MA, -1 = below."""
    span = pd.Timedelta(days=7) if tf == "W" else pd.DateOffset(months=1)
    o = hbars[["High", "Low", "Close"]].reset_index(drop=True)
    forming = dbars[pd.DatetimeIndex(dbars.index).tz_convert("UTC") >= pd.DatetimeIndex(hbars.index).tz_convert("UTC")[-1] + span]
    if len(forming):
        o.loc[len(o)] = [forming["High"].max(), forming["Low"].min(), forming["Close"].iloc[-1]]
    close = o["Close"]
    change = close.diff()
    rsi = 100 - 100 / (1 + rma(change.clip(lower=0), 14) / rma(-change.clip(upper=0), 14))
    side = 1 if rsi.iloc[-1] > rsi.rolling(14).mean().iloc[-1] else -1
    h, l, k = hbars["High"].values, hbars["Low"].values, PLAN_PIVOT
    highs = [h[i] for i in range(k, len(h) - k) if h[i] == h[i - k:i + k + 1].max()]
    lows = [l[i] for i in range(k, len(l) - k) if l[i] == l[i - k:i + k + 1].min()]
    if len(highs) < 2 or len(lows) < 2:
        return 0, side
    c, (h1, h2), (l1, l2) = close.iloc[-1], highs[-2:], lows[-2:]
    up = (h2 > h1 and l2 > l1 and c > l2) or (c > h2 and l2 > l1)
    down = (h2 < h1 and l2 < l1 and c < h2) or (c < l2 and h2 < h1)
    return (1 if up and not down else -1 if down and not up else 0), side


def plan_say(m, w):
    if m == (1, 1) and w == (1, 1):
        return "BUY"
    if m == (-1, -1) and w == (-1, -1):
        return "SELL"
    return "NO"


def plan_table(rows, day):
    arrow = {1: "▲", -1: "▼", 0: "–"}
    out = [f"{'':<8}{'1M':<6}{'1W':<6}", f"{'Market':<8}{'P R':<6}{'P R':<6}Trade"]
    for name in PLAN_NAMES:
        r = rows.get(name, {})
        if "M" not in r or "W" not in r:
            out.append(f"{PLAN_SHORT.get(name, name):<8}no data")
            continue
        m, w = r["M"], r["W"]
        out.append(f"{PLAN_SHORT.get(name, name):<8}{arrow[m[0]]} {arrow[m[1]]}   {arrow[w[0]]} {arrow[w[1]]}   {plan_say(m, w)}")
    legend = ("<i>P = price: ▲ higher highs and lows, ▼ lower highs and lows, – not clear. R = RSI ▲ above / ▼ below its MA. "
              "The running month and week are included. BUY / SELL only when all four agree. This is your filter, not a signal.</i>")
    return f"📌 <b>Check before any trade, {day}</b>\n<pre>" + html.escape("\n".join(out)) + "</pre>\n" + legend


def pin_message(state, message_id):
    """Keep only the newest plan table pinned. A failed pin never stops the run."""
    token, chat = os.environ.get("TELEGRAM_BOT_TOKEN"), os.environ.get("TELEGRAM_CHAT_ID")
    for method, mid in (("unpinChatMessage", state.get("_plan_pin")), ("pinChatMessage", message_id)):
        if not mid:
            continue
        data = urllib.parse.urlencode({"chat_id": chat, "message_id": mid, "disable_notification": "true"}).encode()
        try:
            urllib.request.urlopen(f"https://api.telegram.org/bot{token}/{method}", data=data, timeout=20).read()
        except Exception as e:
            print(f"{method} failed: {type(e).__name__}")
    state["_plan_pin"] = message_id


def htf_table(rows):
    """Current weekly / monthly EMA20 colour per instrument, like the two corner lines of the daily chart."""
    out = [f"{'Ticker':<10}{'Weekly':<15}{'Monthly':<15}"]
    for name in PINK_NAMES:
        if name not in rows:
            continue
        cells = []
        for tf in ("W", "M"):
            st = rows[name].get(tf)
            if not st:
                cells.append("-".ljust(15))
                continue
            since = f"{st['since']:%d %b %y}" if st["since"] is not None else "earlier"
            flag = "*" if st["forming"] else ("~" if st["range"] else "")
            cells.append(f"{'▲' if st['dir'] == 1 else '▼'} {since}{flag}".ljust(15))
        out.append(f"{DIGEST_ALIAS.get(name, name):<10}{cells[0]}{cells[1]}")
    legend = "<i>▲ green (rising), ▼ orange (falling), with the candle where the line turned. * just turned, confirmed at the close. ~ range, flipping.</i>"
    return "📈 <b>Weekly / monthly EMA20 line, as on your daily chart</b>\n<pre>" + html.escape("\n".join(out)) + "</pre>\n" + legend


def pink_line(name, kind, bar_time, price, tf="D"):
    if kind.startswith(("turn_", "tire_")):
        word = "weekly" if tf == "W" else "monthly"
        if kind.startswith("tire_"):
            what = ("still rising, but the RSI is under its MA and there has been no new high for a while" if kind == "tire_up"
                    else "still falling, but the RSI is over its MA and there has been no new low for a while")
            return f"🟣 {name} {tf}~ | the {word} line is TIRING ({what}). Since the {word} candle of {bar_time:%d %b %Y}. Often comes before a colour change."
        up = kind.startswith("turn_green")
        if kind.endswith("_confirmed"):
            return f"✅ {name} {tf}{'▲' if up else '▼'} confirmed | the {word} closed with the {word} EMA20 line {'GREEN (rising)' if up else 'ORANGE (falling)'}. The turn first seen {bar_time:%d %b %Y} stands."
        if kind.endswith("_cancelled"):
            return f"↩️ {name} {tf}{'▲' if up else '▼'} cancelled | the {word} line turned back before the {'week' if tf == 'W' else 'month'} closed. Ignore the earlier {tf}{'▲' if up else '▼'} alert (seen {bar_time:%d %b %Y})."
        status = "Not confirmed until the {} closes.".format("week" if tf == "W" else "month") if kind.endswith("forming") else "Confirmed at the close."
        return (f"{'🟢' if up else '🟠'} {name} {tf}{'▲' if up else '▼'} | the {word} EMA20 line is turning {'GREEN (rising)' if up else 'ORANGE (falling)'}. "
                f"Seen {bar_time:%d %b %Y}; on the {word} chart the line bends from the candle of {price:%d %b %Y}. {status}")
    if tf == "W":
        what = {"bottom": "🔷 {} 1W | D: divergence at a BOTTOM (price closed back above EMA20).",
                "top": "🔷 {} 1W | D: divergence at a TOP (price closed back below EMA20).",
                "green": "🟢 {} 1W | EMA20 turned from orange to GREEN.",
                "orange": "🟠 {} 1W | EMA20 turned from green to ORANGE."}[kind].format(name)
        return f"{what} Close {fmt(price)} (week of {bar_time:%Y-%m-%d})"
    if kind in ("bottom", "top"):
        return (f"🔷 {name} 1D | D: divergence at a {kind.upper()} (price closed back {'above' if kind == 'bottom' else 'below'} EMA20). "
                f"Close {fmt(price)} (candle {bar_time:%Y-%m-%d})")
    what = ("EMA20 still rising, but it is tiring (watch for a turn DOWN)" if kind == "heavy"
            else "EMA20 still falling, but it is tiring (watch for a turn UP)")
    return f"🟣 {name} 1D | {what}. Close {fmt(price)} (candle {bar_time:%Y-%m-%d})"


def pink_scan(args):
    names = [n.strip() for n in args.only.split(",")] if args.only else PINK_NAMES
    state = load_state()
    local = pd.Timestamp.now(tz=PINK_TZ)
    today = local.strftime("%Y-%m-%d")
    daily = not (args.demo or args.dry_run or args.only)      # the real once-a-day run
    if daily and (local.hour < PINK_HOUR or state.get("_pink_date") == today):
        print(f"pink summary: {'already done today' if state.get('_pink_date') == today else f'waiting for {PINK_HOUR}:00 {PINK_TZ}'}")
        return
    found, loaded, htf_rows, plan_rows = [], 0, {}, {}
    for name in names:
        sym = TICKERS_CFG.get(name)
        if not sym:
            print(f"unknown ticker {name}")
            continue
        try:
            bars = load_bars(sym, name, "D")
            if bars is None or len(bars) < 260:
                print(f"{name} D: not enough data ({0 if bars is None else len(bars)} bars)")
                continue
            loaded += 1
            d = indicators(bars)
            times = bars.index                    # the exchange's own date (converting to UTC shows Asia / Europe a day early)
            for i, kind in pink_events(d) + div_events(d):
                if not args.demo and i < len(bars) - (args.lookback or PINK_LOOKBACK):
                    continue
                key, bar_iso = f"{name}|D|{kind}|P", times[i].isoformat()
                if args.demo or state.get(key) != bar_iso:
                    found.append((key, bar_iso, name, kind, times[i], float(d["c"][i])))
        except Exception as e:
            print(f"{name} D: error {type(e).__name__}: {e}")
        try:                                  # Weekly: D marks, only the week that just closed
            bars = load_bars(sym, name, "W")
            if bars is None or len(bars) < 260:
                continue
            d = indicators(bars)
            for i, kind in div_events(d):
                if not args.demo and i < len(bars) - 1:
                    continue
                key, bar_iso = f"{name}|W|{kind}|P", bars.index[i].isoformat()
                if args.demo or state.get(key) != bar_iso:
                    found.append((key, bar_iso, name, kind, bars.index[i], float(d["c"][i])))
        except Exception as e:
            print(f"{name} W: error {type(e).__name__}: {e}")
        try:                                  # Weekly and monthly EMA20 colour changes (forming week / month) and TIRING, read on the daily bars
            dbars = load_bars(sym, name, "D")
            for tf in ("W", "M"):
                hb = load_bars(sym, name, "W") if tf == "W" else load_month_bars(sym)
                if dbars is None or hb is None or len(hb) < 60:
                    continue
                if name in PLAN_NAMES:
                    plan_rows.setdefault(name, {})[tf] = plan_read(dbars, hb, tf)
                evs, st, tir = htf_signals(dbars, hb, tf)
                htf_rows.setdefault(name, {})[tf] = st
                cut = dbars.index[-1] - pd.Timedelta(days=HTF["days"])
                if not args.demo:
                    for pk, pv in list(state.get("_htf_pending", {}).items()):      # earlier "turning" alerts: confirmed at the close, or cancelled
                        if pv["name"] != name or pv["tf"] != tf:
                            continue
                        match = next((e for e in evs if e["day"].isoformat() == pv["day"]), None)
                        base = "turn_green" if pv["dir"] == 1 else "turn_orange"
                        day = pd.Timestamp(pv["day"])
                        if match is None:
                            found.append((f"{name}|{tf}|{base}_x|H", pv["day"], name, base + "_cancelled", day, day))
                        elif not match["forming"]:
                            found.append((f"{name}|{tf}|{base}_c|H", pv["day"], name, base + "_confirmed", day, day))
                for ev in evs:
                    if not args.demo and ev["day"] < cut:
                        continue
                    kind = ("turn_green" if ev["dir"] == 1 else "turn_orange") + ("_forming" if ev["forming"] else "")
                    base = kind.replace("_forming", "")
                    key, bar_iso = f"{name}|{tf}|{base}|H", ev["day"].isoformat()
                    if args.demo or state.get(key) != bar_iso:
                        found.append((key, bar_iso, name, kind, ev["day"], ev["visual"]))
                for tr in (tir if HTF.get("tiring") else []):      # weekly / monthly TIRING marks are switched off (too noisy)
                    if not args.demo and not tr["last"]:
                        continue
                    kind = "tire_up" if tr["td"] == 1 else "tire_dn"
                    key, bar_iso = f"{name}|{tf}|{kind}|H", tr["bar"].isoformat()
                    if args.demo or state.get(key) != bar_iso:
                        found.append((key, bar_iso, name, kind, tr["bar"], tr["bar"]))
                if args.only:
                    print(f"  {name} {tf}: line {'GREEN' if st['dir'] == 1 else 'ORANGE'} since {st['since']:%d %b %y}" + (" | just turned" if st['forming'] else ""))
        except Exception as e:
            print(f"{name} W/M signals: error {type(e).__name__}: {e}")
    if args.demo:                             # the 5 latest past marks, one per instrument, as a sample; no state, no log
        sample = []
        for tf, kinds in (("D", ("heavy", "lifting")), ("D", ("bottom", "top")), ("W", ("bottom", "top", "green", "orange")), ("W", ("turn_green", "turn_orange", "turn_green_forming", "turn_orange_forming", "tire_up", "tire_dn")), ("M", ("turn_green", "turn_orange", "turn_green_forming", "turn_orange_forming", "tire_up", "tire_dn"))):     # 3 latest of each sort
            latest = {f[2]: f for f in sorted(found, key=lambda f: f[4].date()) if f[3] in kinds and f"|{tf}|" in f[0]}
            sample += sorted(latest.values(), key=lambda f: f[4].date())[-3:]
        msg = "\n".join(["\U0001F9EA SAMPLE (past marks, not a live alert)"] + [pink_line(n, k, bt, pr, ky.split("|")[1]) for ky, _, n, k, bt, pr in sample])
        print(msg)
        if not args.dry_run:
            send_telegram(msg)
        return
    if found:
        msg = "\n".join([f"Daily marks, {local:%a %d %b}"] + [pink_line(name, kind, t, price, key.split("|")[1]) for key, _, name, kind, t, price in found])
        print(msg)
        if not args.dry_run:
            send_telegram(msg)
            for key, bar_iso, name, kind, _, price in found:
                state[key] = bar_iso
                if kind.startswith("turn_") and kind.endswith("_forming"):
                    state.setdefault("_htf_pending", {})[f"{name}|{key.split('|')[1]}|{bar_iso}"] = dict(
                        name=name, tf=key.split("|")[1], day=bar_iso, dir=1 if kind.startswith("turn_green") else 0)
                elif kind.endswith(("_confirmed", "_cancelled")):
                    state.get("_htf_pending", {}).pop(f"{name}|{key.split('|')[1]}|{bar_iso}", None)
                append_log(dict(sent_utc=datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M"), ticker=name, timeframe=key.split("|")[1],
                                side="short" if kind in ("heavy", "top", "orange", "tire_up") or kind.startswith("turn_orange") else "long",
                                event={"bottom": "DIV", "top": "DIV", "green": "COL", "orange": "COL"}.get(kind.split("_forming")[0], "HTF" if kind.startswith(("turn_", "tire_")) else "P"), bar_time_utc=bar_iso, price="" if kind.startswith(("turn_", "tire_")) else fmt(price)))
    if htf_rows and not args.demo:
        table = htf_table(htf_rows)
        print(table)
        if not args.dry_run:
            send_telegram(table, as_html=True)
    if plan_rows and not args.demo:           # last, so it is the newest message in the chat
        plan = plan_table(plan_rows, f"{local:%a %d %b}")
        print(plan)
        if not args.dry_run:
            pin_message(state, send_telegram(plan, as_html=True))
    if daily and loaded >= 0.8 * len(names):      # if Yahoo failed for many instruments, try again next hour
        state["_pink_date"] = today
    if not args.dry_run:
        save_state(state)
    print("dry run done" if args.dry_run else f"done, {len(found)} mark(s), {loaded}/{len(names)} instruments loaded")
    if loaded == 0:
        raise SystemExit("No ticker data could be loaded (Yahoo may be blocking this machine).")


# ---------------------------------------------------------------- main
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="print messages, do not send, do not save state or log")
    ap.add_argument("--only", help="comma separated names, e.g. EURUSD,SPX")
    ap.add_argument("--tf", default=",".join(TIMEFRAMES), help="timeframes to scan, e.g. 4H,D,W")
    ap.add_argument("--lookback", type=int, default=None, help="override closed bars to look back")
    ap.add_argument("--demo", action="store_true", help="send the most recent PAST signal of each kind, labelled DEMO")
    ap.add_argument("--digest", action="store_true", help="send (or with --dry-run print) the daily summary now")
    ap.add_argument("--test-telegram", action="store_true", help="send one test message and exit")
    ap.add_argument("--fast", action="store_true", help="scan the fast timeframe (FAST_TF) for the FAST_WATCH list")
    args = ap.parse_args()
    if args.fast:
        args.only, args.tf = ",".join(FAST_WATCH), FAST_TF

    if args.test_telegram:
        send_telegram("✅ RSI scanner (4H, D, W) connected. Test message from rsi_tracker_scanner.py")
        print("test message sent")
        return

    if PINK_ONLY and not args.fast:
        pink_scan(args)
        return

    names = [n.strip() for n in args.only.split(",")] if args.only else list(TICKERS_CFG)
    tfs = [t.strip().upper() for t in args.tf.split(",")]
    state = load_state()
    ledger = paper_load()
    sent = 0
    loaded = 0
    demo = []
    active = []
    watching = {"long": 0, "short": 0}
    for name in names:
        sym = TICKERS_CFG.get(name)
        if not sym:
            print(f"unknown ticker {name}")
            continue
        res = {}
        for tf in tfs:
            try:
                bars = load_bars(sym, name, tf)
                if bars is None or len(bars) < 260:
                    print(f"{name} {tf}: not enough data ({0 if bars is None else len(bars)} bars)")
                    continue
                loaded += 1
                d = indicators(bars)
                times = pd.DatetimeIndex(bars["start"]).tz_convert("UTC")
                res[tf] = dict(times=times, last=len(bars) - 1, sides={}, dd={})
                for side, dd in (("long", d), ("short", mirror(d))):
                    res[tf]["dd"][side] = dd
                    res[tf]["sides"][side] = track(dd, (E_CROSS[tf] if side == "long" else 100 - E_CROSS[tf]) if tf in E_CROSS else None,
                                                   ext_level=EXT_LEVEL.get(tf))
            except SystemExit:
                raise
            except Exception as e:
                print(f"{name} {tf}: error {type(e).__name__}: {e}")

        for side in ("long", "short"):
            status = {tf: STATUS[res[tf]["sides"][side][1]["state"]] for tf in res}
            for tf in res:
                final = res[tf]["sides"][side][1]
                sign = 1 if side == "long" else -1
                if final["state"] == 2:
                    active.append(dict(name=name, tf=tf, side=side, level=sign * final["level"], info=final["info"]))
                elif final["state"] == 1:
                    watching[side] += 1
                times, last = res[tf]["times"], res[tf]["last"]
                lookback = args.lookback or LOOKBACK[tf]
                for i, ev, level, info in res[tf]["sides"][side][0]:
                    if ev not in SEND_EVENTS:
                        continue
                    lvl = sign * level
                    if args.demo:
                        if ev in DEMO_EVENTS:
                            demo.append((times[i], name, tf, side, ev, lvl, info))
                        continue
                    if i < last - lookback + 1:
                        continue
                    plan_txt = paper_register(ledger, name, side, res[tf]["dd"][side], times, i, sign) if (args.fast and ev == "E" and (name in FAST_TICKERS or name in FX)) else ""
                    if ev == "FAIL":
                        plan_txt = break_plan(res[tf]["sides"][side][0], res[tf]["dd"][side], i, sign, side)
                    # 4H keeps its original key format so earlier alerts are not repeated
                    key = f"{name}|{side}|{ev}" if tf == "4H" else f"{name}|{tf}|{side}|{ev}"
                    bar_iso = times[i].isoformat()
                    if state.get(key) == bar_iso:
                        continue
                    msg = message(name, tf, side, ev, lvl, times[i], info, None if args.fast else status) + plan_txt
                    print(msg)
                    if not args.dry_run:
                        send_telegram(msg)
                        state[key] = bar_iso
                        sent += 1
                        if args.fast and ev == "E" and name in FAST_TICKERS and os.environ.get("ETORO_DEMO_ORDERS") == "1":
                            rec = ledger.get(f"{name}|{side}|{times[i].isoformat()}")
                            p = paper_plan(res[tf]["dd"][side], i, stop_room(name), EXT_LEVEL.get(tf))
                            if rec is not None and p is not None and "demo" not in rec:
                                import etoro_demo      # DEMO account only; see etoro_demo.py
                                rec["demo"] = etoro_demo.place(
                                    name, side, (p["entry"] - p["stop"]) / abs(p["entry"]),
                                    (p["target"] - p["entry"]) / abs(p["entry"]), rec["id"])
                                send_telegram(etoro_demo.describe(name, side, rec["demo"]))
                        append_log(dict(
                            sent_utc=datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M"), ticker=name,
                            timeframe=tf, side=side, event=ev, bar_time_utc=times[i].isoformat(),
                            price=fmt(info["price"] * sign) if info else "", line_level=fmt(lvl) if lvl == lvl else "",
                            risk_pct=f"{info['risk_pct']:.2f}" if info and ok(info["risk_pct"]) else "",
                            ema200_room_pct=f"{info['room_pct']:.2f}" if info else "",
                            reward_risk=f"{info['rr']:.2f}" if info and ok(info["rr"]) else "",
                            score=info["score"] if info else "",
                            same_side_status=" ".join(f"{k}:{v}" for k, v in status.items())))

        if not args.fast and not args.demo:
            for tf in res:
                if tf not in COIL_TFS:
                    continue
                times, last = res[tf]["times"], res[tf]["last"]
                lookback = args.lookback or LOOKBACK[tf]
                for i, rank, gap, dist, rsi in coil_events(res[tf]["dd"]["long"]):
                    if i < last - lookback + 1:
                        continue
                    key, bar_iso = f"{name}|{tf}|K", times[i].isoformat()
                    if state.get(key) == bar_iso:
                        continue
                    msg = coil_message(name, tf, times[i], rank, gap, dist, rsi, float(res[tf]["dd"]["long"]["c"][i]))
                    print(msg)
                    if not args.dry_run:
                        send_telegram(msg)
                        state[key] = bar_iso
                        sent += 1
                        append_log(dict(sent_utc=datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M"), ticker=name, timeframe=tf,
                                        side="-", event="K", bar_time_utc=bar_iso, price=fmt(float(res[tf]["dd"]["long"]["c"][i]))))

        if not args.fast and not args.demo and name in X_NAMES and X_TF in tfs:
            xr = res.get(X_TF)
            if name in X_SYMBOL:                      # futures data for this alert only (price levels differ a little from the CFD)
                xr = None
                try:
                    bars = load_4h(X_SYMBOL[name], name, continuous=True)
                    if bars is not None and len(bars) >= 260:
                        d = indicators(bars)
                        xr = dict(times=pd.DatetimeIndex(bars["start"]).tz_convert("UTC"), last=len(bars) - 1,
                                  dd=dict(long=d, short=mirror(d)), sides={})
                        for side, dd in xr["dd"].items():
                            xr["sides"][side] = track(dd, None, ext_level=EXT_LEVEL.get(X_TF))
                except Exception as e:
                    print(f"{name} {X_TF} futures: error {type(e).__name__}: {e}")
            if xr is not None:
                times, last = xr["times"], xr["last"]
                lookback = args.lookback or LOOKBACK[X_TF]
                d = xr["dd"]["long"]
                for i, direction, e100 in break_events(d):
                    if i < last - lookback + 1:
                        continue
                    side = "long" if direction == 1 else "short"
                    key, bar_iso = f"{name}|{X_TF}|{side}|X", times[i].isoformat()
                    if state.get(key) == bar_iso:
                        continue
                    events, final = xr["sides"][side]
                    e_recent = any(ev == "E" and 0 <= i - j <= CONF["win"] for j, ev, _, _ in events)
                    msg = break_message(name, direction, times[i], float(d["c"][i]), e100, float(d["emas"][i]), float(d["atr"][i]),
                                        final["states"][i] == 2, e_recent)
                    if name in X_SYMBOL:
                        msg += chr(10) + "(futures data: levels differ a little from your chart)"
                    print(msg)
                    if not args.dry_run:
                        send_telegram(msg)
                        state[key] = bar_iso
                        sent += 1
                        append_log(dict(sent_utc=datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M"), ticker=name, timeframe=X_TF,
                                        side=side, event="X", bar_time_utc=bar_iso, price=fmt(float(d["c"][i]))))

        if not args.fast and not args.demo and name in C_NAMES:
            for tf in res:
                if tf not in C_TFS or (tf == X_TF and name in X_NAMES):
                    continue
                times, last = res[tf]["times"], res[tf]["last"]
                lookback = args.lookback or LOOKBACK[tf]
                for side in ("long", "short"):
                    sign = 1 if side == "long" else -1
                    dd = res[tf]["dd"][side]
                    for i, stop, e100, why in conf_events(dd, res[tf]["sides"][side][0], res[tf]["sides"][side][1]):
                        if i < last - lookback + 1:
                            continue
                        key, bar_iso = f"{name}|{tf}|{side}|C", times[i].isoformat()
                        if state.get(key) == bar_iso:
                            continue
                        msg = conf_message(name, tf, side, times[i], sign * float(dd["c"][i]), sign * e100,
                                           sign * float(dd["emas"][i]), float(dd["atr"][i]), sign * stop, why)
                        print(msg)
                        if not args.dry_run:
                            send_telegram(msg)
                            state[key] = bar_iso
                            sent += 1
                            append_log(dict(sent_utc=datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M"), ticker=name, timeframe=tf,
                                            side=side, event="C", bar_time_utc=bar_iso, price=fmt(sign * float(dd["c"][i]))))

        if args.fast and FAST_TF in res:
            for side in ("long", "short"):
                for m in paper_update(ledger, name, side, res[FAST_TF]["dd"][side], res[FAST_TF]["times"]):
                    print(m)
                    if not args.dry_run:
                        send_telegram(m)

    if args.demo:
        # most recent past signal of each kind per timeframe and side, labelled DEMO; does not touch state or log
        latest = {}
        for t, name, tf, side, ev, lvl, info in demo:
            k = (tf, side, ev)
            if k not in latest or t > latest[k][0]:
                latest[k] = (t, name, tf, side, ev, lvl, info)
        for t, name, tf, side, ev, lvl, info in sorted(latest.values(), key=lambda x: (x[2], x[0])):
            msg = "🧪 DEMO (past signal, not live) " + message(name, tf, side, ev, lvl, t, info)
            print(msg)
            if not args.dry_run:
                send_telegram(msg)
        print(f"demo done, {len(latest)} message(s)")
        return

    # daily summary of everything currently active
    now = datetime.now(timezone.utc)
    today = now.strftime("%Y-%m-%d")
    due = (not args.only) and not args.fast and now.hour >= DIGEST_HOUR_UTC and state.get("_digest_date") != today
    if args.fast and not args.dry_run:
        paper_save(ledger)
    if loaded and (args.digest or due):
        send_digest(build_digest(active, watching, now, paper_stats(ledger)), args.dry_run)
        if not args.dry_run:
            state["_digest_date"] = today

    if not args.dry_run:
        save_state(state)
    total = len(names) * len(tfs)
    print(f"done, {sent} message(s) sent, {loaded}/{total} ticker-timeframes loaded" if not args.dry_run else "dry run done")
    if loaded == 0:
        raise SystemExit("No ticker data could be loaded (Yahoo may be blocking this machine).")


if __name__ == "__main__":
    main()
