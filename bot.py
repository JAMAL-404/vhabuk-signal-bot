#!/usr/bin/env python3
"""VHABUK Signal Bot by Rafsan — real market only, no OTC.
Stdlib only. Token from BOT_TOKEN env var. Health server on PORT.
Signal logic mirrors VHABUK-Indicator.pine, threshold score>=3, diff>=2.
"""
import os, json, time, threading, urllib.request, urllib.parse
from http.server import BaseHTTPRequestHandler, HTTPServer
from datetime import datetime, timezone, timedelta

TOKEN = os.environ.get("BOT_TOKEN", "")
PORT = int(os.environ.get("PORT", "10000"))
DHAKA = timezone(timedelta(hours=6))
MIN_SCORE, MIN_DIFF = 3, 2
STALE_SECONDS = 300  # last closed candle older than 5 min = market closed/stale

# key -> (label, kind, symbol, source label)
ASSETS = {
    "EURUSD": ("EUR/USD", "yahoo", "EURUSD=X", "Yahoo Finance (real forex)"),
    "GBPUSD": ("GBP/USD", "yahoo", "GBPUSD=X", "Yahoo Finance (real forex)"),
    "USDJPY": ("USD/JPY", "yahoo", "USDJPY=X", "Yahoo Finance (real forex)"),
    "AUDUSD": ("AUD/USD", "yahoo", "AUDUSD=X", "Yahoo Finance (real forex)"),
    "USDCAD": ("USD/CAD", "yahoo", "USDCAD=X", "Yahoo Finance (real forex)"),
    "XAUUSD": ("XAU/USD (Gold)", "kraken", "PAXGUSD", "Kraken PAXG (gold-backed, tracks XAU/USD)"),
    "BTCUSD": ("BTC/USD", "kraken", "XBTUSD", "Kraken (real crypto)"),
    "ETHUSD": ("ETH/USD", "kraken", "ETHUSD", "Kraken (real crypto)"),
    "BNBUSD": ("BNB/USD", "kraken", "BNBUSD", "Kraken (real crypto)"),
    "SOLUSD": ("SOL/USD", "kraken", "SOLUSD", "Kraken (real crypto)"),
}
ORDER = list(ASSETS.keys())

def http_json(url):
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=15) as r:
        return json.loads(r.read().decode())

def fetch_candles(key):
    """Return list of [ts, o, h, l, c] 1m candles, oldest first."""
    label, kind, sym, source = ASSETS[key]
    if kind == "yahoo":
        url = ("https://query1.finance.yahoo.com/v8/finance/chart/"
               + urllib.parse.quote(sym) + "?interval=1m&range=2d")
        d = http_json(url)
        r = d["chart"]["result"][0]
        ts = r.get("timestamp") or []
        q = r["indicators"]["quote"][0]
        out = []
        for i, t in enumerate(ts):
            o, h, l, c = q["open"][i], q["high"][i], q["low"][i], q["close"][i]
            if None in (o, h, l, c):
                continue
            out.append([int(t), float(o), float(h), float(l), float(c)])
        return out
    else:  # kraken
        url = f"https://api.kraken.com/0/public/OHLC?pair={sym}&interval=1"
        d = http_json(url)
        if d.get("error"):
            raise RuntimeError(str(d["error"]))
        rows = [v for k, v in d["result"].items() if k != "last"][0]
        return [[int(x[0]), float(x[1]), float(x[2]), float(x[3]), float(x[4])] for x in rows]

def ema(values, length):
    k = 2 / (length + 1)
    e = values[0]
    for v in values[1:]:
        e = v * k + e * (1 - k)
    return e

def vhabuk(candles):
    """candles oldest-first; last may be running. Score from last CLOSED candle,
    mirroring VHABUK-Indicator.pine. Returns dict."""
    now = int(time.time())
    closed = [c for c in candles if c[0] + 60 <= now]
    if len(closed) < 25:
        closed = candles[:-1] if len(candles) > 25 else candles
    prev, prev2 = closed[-1], closed[-2]
    current_open = candles[-1][1] if candles[-1][0] + 60 > now else prev[4]
    closes = [c[4] for c in closed]
    ema_fast, ema_slow = ema(closes, 9), ema(closes, 21)
    uptrend, downtrend = ema_fast > ema_slow, ema_fast < ema_slow

    o, h, l, c = prev[1], prev[2], prev[3], prev[4]
    body = abs(c - o)
    rng = max(h - l, 1e-12)
    upper = h - max(o, c)
    lower = min(o, c) - l
    is_green, is_red = c > o, c < o
    is_doji = body / rng < 0.10
    powerless = body / rng < 0.35
    big_upper = upper > body and upper / rng > 0.35
    big_lower = lower > body and lower / rng > 0.35
    only_upper = upper / rng > 0.15 and lower / rng < 0.05
    only_lower = lower / rng > 0.15 and upper / rng < 0.05
    no_wick = upper / rng < 0.05 and lower / rng < 0.05
    equal_wicks = abs(upper - lower) / rng < 0.10 and upper / rng > 0.10

    o2, h2, l2, c2 = prev2[1], prev2[2], prev2[3], prev2[4]
    body2 = abs(c2 - o2)
    rng2 = max(h2 - l2, 1e-12)
    powerless2 = body2 / rng2 < 0.35
    is_red2, is_green2 = c2 < o2, c2 > o2
    equal_body = abs(body - body2) / max(body, body2, 1e-12) < 0.10
    tick = rng * 0.001
    gap_up = current_open > c + tick
    gap_down = current_open < c - tick

    up = down = 0
    if powerless and is_red: up += 2
    if is_red and only_upper: up += 2
    if is_green and upper > lower: up += 1
    if is_green and big_upper: up += 2
    if uptrend and powerless2 and is_red2 and is_green: up += 2
    if powerless and is_green: down += 2
    if is_green and only_lower: down += 2
    if is_red and lower > upper: down += 1
    if is_red and big_lower: down += 2
    if downtrend and powerless2 and is_green2 and is_red: down += 2
    if no_wick:
        up += 1 if is_red else 0
        down += 1 if is_green else 0
    if equal_body and not is_doji:
        up += 1 if is_red else 0
        down += 1 if is_green else 0
    if equal_wicks:
        up += 1 if is_green else 0
        down += 1 if is_red else 0
    if gap_up: up += 2
    if gap_down: down += 2

    if up >= MIN_SCORE and up - down >= MIN_DIFF:
        signal = "UP \u2191"
    elif down >= MIN_SCORE and down - up >= MIN_DIFF:
        signal = "DOWN \u2193"
    else:
        signal = "WAIT"
    trend = "UPTREND" if uptrend else "DOWNTREND" if downtrend else "FLAT"
    return {"price": candles[-1][4], "trend": trend, "up": up, "down": down,
            "signal": signal, "candle_ts": prev[0], "doji": is_doji}

def fmt_price(key, p):
    if key in ("BTCUSD", "ETHUSD", "BNBUSD", "XAUUSD"):
        return f"{p:,.2f}"
    if key == "USDJPY":
        return f"{p:.3f}"
    return f"{p:.5f}"

def signal_message(key):
    label, kind, sym, source = ASSETS[key]
    candles = fetch_candles(key)
    if not candles:
        return f"\u26a0\ufe0f {label}: no data from {source} right now. Try again."
    now = int(time.time())
    closed = [c for c in candles if c[0] + 60 <= now]
    last_closed_ts = closed[-1][0] if closed else candles[-1][0]
    last_time = datetime.fromtimestamp(last_closed_ts, DHAKA).strftime("%d %b %Y, %I:%M %p")
    if now - (last_closed_ts + 60) > STALE_SECONDS:
        return (f"\U0001f512 {label} \u2014 MARKET CLOSED / STALE\n"
                f"Last 1m candle: {last_time} (Asia/Dhaka)\n"
                f"Last price: {fmt_price(key, candles[-1][4])}\n"
                f"Source: {source}\n"
                f"No signal while market is closed. Real market only, no OTC.")
    r = vhabuk(candles)
    candle_time = datetime.fromtimestamp(r["candle_ts"], DHAKA).strftime("%I:%M %p")
    emoji = "\U0001f7e2" if r["signal"].startswith("UP") else "\U0001f534" if r["signal"].startswith("DOWN") else "\u23f3"
    msg = (f"{emoji} {label} \u2014 VHABUK SIGNAL\n"
           f"Signal: {r['signal']}\n"
           f"Price: {fmt_price(key, r['price'])}\n"
           f"Trend: {r['trend']} (EMA 9/21)\n"
           f"UP score: {r['up']} | DOWN score: {r['down']}\n"
           f"Based on closed 1m candle: {candle_time} (Asia/Dhaka)\n"
           f"Source: {source}\n")
    if r["doji"]:
        msg += "Note: last candle is Doji.\n"
    msg += "\u26a0\ufe0f Rule-based signal, win is not guaranteed. Demo first."
    return msg

# ── Telegram ─────────────────────────────────────────────────────────────
def tg(method, payload):
    url = f"https://api.telegram.org/bot{TOKEN}/{method}"
    req = urllib.request.Request(url, data=json.dumps(payload).encode(),
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=35) as r:
        return json.loads(r.read().decode())

def menu_keyboard():
    rows = []
    for i in range(0, len(ORDER), 2):
        row = []
        for key in ORDER[i:i+2]:
            row.append({"text": ASSETS[key][0], "callback_data": f"sig:{key}"})
        rows.append(row)
    return {"inline_keyboard": rows}

def record_user(user):
    try:
        try:
            users = json.load(open("users.json"))
        except Exception:
            users = {}
        uid = str(user.get("id"))
        if uid not in users:
            users[uid] = {"name": user.get("first_name", ""),
                          "username": user.get("username", ""),
                          "first_seen": datetime.now(DHAKA).isoformat()}
            json.dump(users, open("users.json", "w"), indent=1)
    except Exception as e:
        print("users.json error:", e)

WELCOME = ("\U0001f4ca VHABUK SIGNAL BOT\n"
           "Real market only, no OTC.\n"
           "Tap an asset to get its live VHABUK signal (1m):")

def handle_update(u):
    if "callback_query" in u:
        cq = u["callback_query"]
        chat_id = cq["message"]["chat"]["id"]
        data = cq.get("data", "")
        try:
            tg("answerCallbackQuery", {"callback_query_id": cq["id"], "text": "Checking market..."})
        except Exception:
            pass
        if data.startswith("sig:"):
            key = data[4:]
            try:
                text = signal_message(key)
            except Exception as e:
                text = f"\u26a0\ufe0f Could not fetch data right now. Try again in a moment. ({e})"
            tg("sendMessage", {"chat_id": chat_id, "text": text,
                               "reply_markup": menu_keyboard()})
        return
    msg = u.get("message") or {}
    chat_id = (msg.get("chat") or {}).get("id")
    text = (msg.get("text") or "").strip()
    if not chat_id:
        return
    if text.startswith("/start") or text.startswith("/signal"):
        record_user(msg.get("from") or {})
        tg("sendMessage", {"chat_id": chat_id, "text": WELCOME,
                           "reply_markup": menu_keyboard()})

class Health(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"VHABUK Signal Bot OK")
    def log_message(self, *a):
        pass

def main():
    threading.Thread(target=lambda: HTTPServer(("0.0.0.0", PORT), Health).serve_forever(),
                     daemon=True).start()
    if not TOKEN:
        print("BOT_TOKEN not set — health server only. Set BOT_TOKEN env var.")
        while True:
            time.sleep(3600)
    print("VHABUK Signal Bot running (polling)...")
    offset = 0
    while True:
        try:
            d = tg("getUpdates", {"offset": offset, "timeout": 30})
            for u in d.get("result", []):
                offset = u["update_id"] + 1
                try:
                    handle_update(u)
                except Exception as e:
                    print("handle error:", e)
        except Exception as e:
            print("poll error:", e)
            time.sleep(5)

if __name__ == "__main__":
    main()
