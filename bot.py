#!/usr/bin/env python3
"""VHABUK Signal Bot by Rafsan — real market only, no OTC.
Stdlib only. Token from BOT_TOKEN env var. Health server on PORT.
Signal logic mirrors VHABUK-Indicator.pine, threshold score>=3, diff>=2.
"""
import os, json, time, threading, urllib.request, urllib.parse, zlib, struct, uuid
from http.server import BaseHTTPRequestHandler, HTTPServer
from datetime import datetime, timezone, timedelta

TOKEN = os.environ.get("BOT_TOKEN", "")
PORT = int(os.environ.get("PORT", "10000"))
DHAKA = timezone(timedelta(hours=6))
MIN_SCORE, MIN_DIFF = 3, 2
STALE_SECONDS = 180  # last closed candle older than 3 min = market closed/stale

def forex_closed(now_ts=None):
    """Real forex closed Sat/Sun and Jan 1 / Dec 25 holidays (UTC).
    Some feeds (e.g. Yahoo AUDUSD=X) keep ticking on holidays, so this
    check runs before any signal is shown."""
    dt = datetime.fromtimestamp(now_ts or time.time(), timezone.utc)
    if dt.weekday() >= 5:  # Saturday, Sunday
        return True
    if (dt.month, dt.day) in ((1, 1), (12, 25)):
        return True
    return False

def _forex_open_at(dt):
    """Forex week: opens Sunday 22:00 UTC, closes Friday 22:00 UTC.
    Jan 1 / Dec 25 (UTC) are holidays."""
    if (dt.month, dt.day) in ((1, 1), (12, 25)):
        return False
    wd = dt.weekday()  # Mon=0 .. Sun=6
    if wd == 5:  # Saturday
        return False
    if wd == 6 and dt.hour < 22:  # Sunday before open
        return False
    if wd == 4 and dt.hour >= 22:  # Friday after close
        return False
    return True

def next_forex_open(now_ts=None, stale_only=False):
    """Next market-open time (UTC datetime).
    Closed (weekend/holiday): first closed->open transition ahead.
    Stale-only on a weekday: next 22:00 UTC (4:00 AM Dhaka)."""
    now = datetime.fromtimestamp(now_ts or time.time(), timezone.utc)
    if stale_only:
        cand = now.replace(hour=22, minute=0, second=0, microsecond=0)
        if cand <= now:
            cand += timedelta(days=1)
        while not _forex_open_at(cand + timedelta(minutes=1)):
            cand += timedelta(days=1)
        return cand
    t = now.replace(second=0, microsecond=0) + timedelta(minutes=1)
    for _ in range(60 * 24 * 10):
        if _forex_open_at(t) and not _forex_open_at(t - timedelta(minutes=1)):
            return t
        t += timedelta(minutes=1)
    return t

def opens_line(now_ts=None, stale_only=False):
    dt = next_forex_open(now_ts, stale_only).astimezone(DHAKA)
    return "Opens: " + dt.strftime("%a %d %b") + " \u00b7 " + dt.strftime("%I:%M %p").lstrip("0")

# key -> (label, kind, symbol, source label)
ASSETS = {
    "EURUSD": ("EUR/USD", "yahoo", "EURUSD=X", "Yahoo Finance (real forex)"),
    "GBPUSD": ("GBP/USD", "yahoo", "GBPUSD=X", "Yahoo Finance (real forex)"),
    "USDJPY": ("USD/JPY", "yahoo", "USDJPY=X", "Yahoo Finance (real forex)"),
    "AUDUSD": ("AUD/USD", "yahoo", "AUDUSD=X", "Yahoo Finance (real forex)"),
    "USDCAD": ("USD/CAD", "yahoo", "USDCAD=X", "Yahoo Finance (real forex)"),
}
ORDER = list(ASSETS.keys())
BUTTON_LOOK = {
    "EURUSD": ("\U0001f4b6", "success"),
    "GBPUSD": ("\U0001f4b7", "primary"),
    "USDJPY": ("\U0001f4b4", "danger"),
    "AUDUSD": ("\U0001f1e6\U0001f1fa", "primary"),
    "USDCAD": ("\U0001f1e8\U0001f1e6", "danger"),
}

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
    if key == "USDJPY":
        return f"{p:.3f}"
    return f"{p:.5f}"

def signal_message(key, candles=None):
    label = ASSETS[key][0]
    if candles is None:
        candles = fetch_candles(key)
    if not candles:
        return f"\u26a0\ufe0f <b>{label}</b>\nNo data now. Try again."
    now = int(time.time())
    closed = [c for c in candles if c[0] + 60 <= now]
    last_closed_ts = closed[-1][0] if closed else candles[-1][0]
    last_time = datetime.fromtimestamp(last_closed_ts, DHAKA).strftime("%I:%M %p")
    closed_now = forex_closed(now)
    if closed_now or now - (last_closed_ts + 60) > STALE_SECONDS:
        return (f"\U0001f512 <b>{label}</b>\n"
                f"Market closed \u00b7 {fmt_price(key, candles[-1][4])} \u00b7 {last_time}\n"
                f"\U0001f513 {opens_line(now, stale_only=not closed_now)}")
    r = vhabuk(candles)
    candle_time = datetime.fromtimestamp(r["candle_ts"], DHAKA).strftime("%I:%M %p")
    emoji = "\U0001f7e2" if r["signal"].startswith("UP") else "\U0001f534" if r["signal"].startswith("DOWN") else "\u23f3"
    return (f"\U0001f4ca <b>{label}</b>\n"
            f"{emoji} Next candle: <b>{r['signal']}</b>\n"
            f"Price: <b>{fmt_price(key, r['price'])}</b> \u00b7 \U0001f550 {candle_time}")

# ── Chart image (pure stdlib PNG) ────────────────────────────────────
_FONT = {
 "A":("01110","10001","10001","11111","10001","10001","10001"),
 "B":("11110","10001","10001","11110","10001","10001","11110"),
 "C":("01110","10001","10000","10000","10000","10001","01110"),
 "D":("11100","10010","10001","10001","10001","10010","11100"),
 "E":("11111","10000","10000","11110","10000","10000","11111"),
 "F":("11111","10000","10000","11110","10000","10000","10000"),
 "G":("01110","10001","10000","10111","10001","10001","01111"),
 "H":("10001","10001","10001","11111","10001","10001","10001"),
 "I":("01110","00100","00100","00100","00100","00100","01110"),
 "J":("00111","00010","00010","00010","00010","10010","01100"),
 "K":("10001","10010","10100","11000","10100","10010","10001"),
 "L":("10000","10000","10000","10000","10000","10000","11111"),
 "M":("10001","11011","10101","10101","10001","10001","10001"),
 "N":("10001","11001","10101","10011","10001","10001","10001"),
 "O":("01110","10001","10001","10001","10001","10001","01110"),
 "P":("11110","10001","10001","11110","10000","10000","10000"),
 "Q":("01110","10001","10001","10001","10101","10010","01101"),
 "R":("11110","10001","10001","11110","10100","10010","10001"),
 "S":("01111","10000","10000","01110","00001","00001","11110"),
 "T":("11111","00100","00100","00100","00100","00100","00100"),
 "U":("10001","10001","10001","10001","10001","10001","01110"),
 "V":("10001","10001","10001","10001","10001","01010","00100"),
 "W":("10001","10001","10001","10101","10101","10101","01010"),
 "X":("10001","01010","00100","00100","00100","01010","10001"),
 "Y":("10001","10001","01010","00100","00100","00100","00100"),
 "Z":("11111","00001","00010","00100","01000","10000","11111"),
 "0":("01110","10001","10011","10101","11001","10001","01110"),
 "1":("00100","01100","00100","00100","00100","00100","01110"),
 "2":("01110","10001","00001","00010","00100","01000","11111"),
 "3":("11111","00010","00100","00010","00001","10001","01110"),
 "4":("00010","00110","01010","10010","11111","00010","00010"),
 "5":("11111","10000","11110","00001","00001","10001","01110"),
 "6":("00110","01000","10000","11110","10001","10001","01110"),
 "7":("11111","00001","00010","00100","01000","01000","01000"),
 "8":("01110","10001","10001","01110","10001","10001","01110"),
 "9":("01110","10001","10001","01111","00001","00010","01100"),
 "/":("00001","00010","00010","00100","01000","01000","10000"),
 ".":("00000","00000","00000","00000","00000","01100","01100"),
 ":":("00000","01100","01100","00000","01100","01100","00000"),
 "-":("00000","00000","00000","01110","00000","00000","00000"),
 " ":("00000",)*7,
}

def _png(w, h, px):
    raw = b"".join(b"\x00" + bytes(px[y*w*3:(y+1)*w*3]) for y in range(h))
    def chunk(t, d):
        return struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t+d) & 0xffffffff)
    return (b"\x89PNG\r\n\x1a\n"
            + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw, 6))
            + chunk(b"IEND", b""))

def chart_png(key, candles):
    """Quotex-style candlestick PNG from real fetched 1m candles (last ~35)."""
    # Drop flat filler candles feeds repeat after market close, so the
    # chart shows the last real movement instead of a flat line / jump.
    real = [c for c in candles if not (c[1] == c[2] == c[3] == c[4])]
    if len(real) >= 35:
        trimmed = real
    else:
        # Some Yahoo pairs give only a close line (o=h=l=c). Build candles
        # from consecutive distinct closes: open = previous close.
        trimmed, prev_c = [], None
        for c in candles:
            if prev_c is not None and c[4] == prev_c:
                continue
            o = prev_c if prev_c is not None else c[4]
            trimmed.append([c[0], o, max(o, c[4]), min(o, c[4]), c[4]])
            prev_c = c[4]
        trimmed = trimmed or list(candles)
    data = trimmed[-35:]
    # EMA9 / EMA21 series aligned to data (computed over full history)
    def ema_series(length):
        k = 2 / (length + 1)
        e = trimmed[0][4]
        out = [e]
        for c in trimmed[1:]:
            e = c[4] * k + e * (1 - k)
            out.append(e)
        return out[-len(data):]
    ema9, ema21 = ema_series(9), ema_series(21)
    W, H = 1280, 720
    px = bytearray(W*H*3)
    def rect(x0, y0, x1, y1, col):
        x0, x1 = max(0, int(x0)), min(W-1, int(x1))
        y0, y1 = max(0, int(y0)), min(H-1, int(y1))
        if x1 < x0 or y1 < y0:
            return
        row = bytes(col) * (x1-x0+1)
        for y in range(y0, y1+1):
            i = (y*W+x0)*3
            px[i:i+len(row)] = row
    def line(xa, ya, xb, yb, col, thick=3):
        steps = max(abs(xb-xa), abs(yb-ya), 1)
        for s in range(steps+1):
            x = xa + (xb-xa)*s/steps
            y = ya + (yb-ya)*s/steps
            rect(x-thick//2, y-thick//2, x-thick//2+thick-1, y-thick//2+thick-1, col)
    # Quotex dark navy background
    for y in range(H):
        t = y/H
        rect(0, y, W-1, y, (11, int(21+6*t), int(38+10*t)))
    def text(x, y, s, scale, col):
        for ch in s.upper():
            g = _FONT.get(ch, _FONT[" "])
            for ry, ln in enumerate(g):
                for rx, bit in enumerate(ln):
                    if bit == "1":
                        rect(x+rx*scale, y+ry*scale, x+rx*scale+scale-1, y+ry*scale+scale-1, col)
            x += 6*scale
        return x
    def tw(s, scale):
        return len(s)*6*scale
    label = ASSETS[key][0]
    price = data[-1][4]
    up_last = data[-1][4] >= data[-1][1]
    tstr = datetime.fromtimestamp(data[-1][0], DHAKA).strftime("%I:%M %p").lstrip("0")
    # header: asset big, price, time, EMA legend
    text(28, 24, label, 7, (255, 255, 255))
    hx = 28 + tw(label, 7) + 24
    text(hx, 34, fmt_price(key, price), 5, (34, 197, 94) if up_last else (239, 68, 68))
    text(28, 82, "1M  " + tstr, 3, (148, 163, 184))
    lx = W - 430
    rect(lx, 40, lx+34, 44, (249, 115, 22)); text(lx+44, 30, "EMA9", 3, (249, 115, 22))
    rect(lx+180, 40, lx+214, 44, (56, 189, 248)); text(lx+224, 30, "EMA21", 3, (56, 189, 248))
    rect(0, 116, W-1, 117, (30, 45, 75))
    # plot area + right price scale
    x0, x1, y0, y1 = 20, W-152, 132, H-58
    hi = max(max(c[2] for c in data), max(ema9), max(ema21))
    lo = min(min(c[3] for c in data), min(ema9), min(ema21))
    pad = (hi-lo)*0.10 or hi*0.001 or 1e-6
    hi += pad; lo -= pad
    def Y(p):
        return int(y0 + (hi-p)/(hi-lo)*(y1-y0))
    slot = (x1-x0)/len(data)
    # grid + price labels
    for i in range(7):
        p = lo + (hi-lo)*i/6
        gy = Y(p)
        rect(x0, gy, x1, gy, (24, 38, 64))
        text(x1+14, gy-10, fmt_price(key, p), 2, (148, 163, 184))
    for i in range(0, len(data), 5):
        gx = int(x0 + slot*i + slot/2)
        rect(gx, y0, gx, y1, (20, 32, 56))
    rect(x1+6, y0, x1+7, y1, (30, 45, 75))
    # current candle highlight column
    cx_last = int(x0 + slot*(len(data)-1) + slot/2)
    rect(cx_last-slot/2+2, y0, cx_last+slot/2-2, y1, (18, 34, 62))
    # candles
    bw = max(10, int(slot*0.66))
    centers = []
    for i, c in enumerate(data):
        cx = int(x0 + slot*i + slot/2)
        centers.append(cx)
        green = c[4] >= c[1]
        col = (34, 197, 94) if green else (239, 68, 68)
        rect(cx-1, Y(c[2]), cx+1, Y(c[3]), col)  # wick
        top, bot = Y(max(c[1], c[4])), Y(min(c[1], c[4]))
        rect(cx-bw//2, top, cx-bw//2+bw-1, max(bot, top+6), col)  # body
        if i == len(data)-1:  # outline current candle
            rect(cx-bw//2-3, top-3, cx+bw//2+2, top-2, (250, 204, 21))
            rect(cx-bw//2-3, max(bot, top+6)+2, cx+bw//2+2, max(bot, top+6)+3, (250, 204, 21))
    # EMA lines
    for series, col in ((ema21, (56, 189, 248)), (ema9, (249, 115, 22))):
        for i in range(1, len(data)):
            line(centers[i-1], Y(series[i-1]), centers[i], Y(series[i]), col, 3)
    # last-price dashed line + tag
    ly = Y(price)
    for x in range(x0, x1, 16):
        rect(x, ly, min(x+9, x1), ly+1, (250, 204, 21))
    tag_col = (34, 197, 94) if up_last else (239, 68, 68)
    rect(x1+8, ly-17, W-8, ly+17, tag_col)
    ps = fmt_price(key, price)
    text(x1+8 + (W-16-(x1+8)-tw(ps, 2))//2, ly-7, ps, 2, (255, 255, 255))
    # bottom time labels
    rect(x0, y1+8, x1, y1+9, (30, 45, 75))
    for i in range(0, len(data), 6):
        ts = datetime.fromtimestamp(data[i][0], DHAKA).strftime("%H:%M")
        text(centers[i]-tw(ts, 2)//2, y1+20, ts, 2, (148, 163, 184))
    return _png(W, H, px)

def tg_photo(chat_id, png, caption):
    boundary = "----vhabuk" + uuid.uuid4().hex
    parts = []
    def field(name, value):
        parts.append(f"--{boundary}\r\nContent-Disposition: form-data; name=\"{name}\"\r\n\r\n{value}\r\n".encode())
    field("chat_id", str(chat_id))
    field("caption", caption)
    field("parse_mode", "HTML")
    field("reply_markup", json.dumps(menu_keyboard()))
    parts.append(f"--{boundary}\r\nContent-Disposition: form-data; name=\"photo\"; filename=\"chart.png\"\r\nContent-Type: image/png\r\n\r\n".encode() + png + b"\r\n")
    parts.append(f"--{boundary}--\r\n".encode())
    req = urllib.request.Request(f"https://api.telegram.org/bot{TOKEN}/sendPhoto",
        data=b"".join(parts),
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
    with urllib.request.urlopen(req, timeout=35) as r:
        return json.loads(r.read().decode())

def send_signal(chat_id, key):
    try:
        candles = fetch_candles(key)
        caption = signal_message(key, candles)
    except Exception:
        tg("sendMessage", {"chat_id": chat_id, "text": "\u26a0\ufe0f Try again in a moment.",
                           "parse_mode": "HTML", "reply_markup": menu_keyboard()})
        return
    try:
        if not candles:
            raise ValueError("no candles")
        tg_photo(chat_id, chart_png(key, candles), caption)
    except Exception as e:
        print("photo error:", e)
        tg("sendMessage", {"chat_id": chat_id, "text": caption, "parse_mode": "HTML",
                           "reply_markup": menu_keyboard()})

# ── Telegram ─────────────────────────────────────────────────────────────
def tg(method, payload):
    url = f"https://api.telegram.org/bot{TOKEN}/{method}"
    req = urllib.request.Request(url, data=json.dumps(payload).encode(),
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=35) as r:
        return json.loads(r.read().decode())

def menu_keyboard():
    def btn(key):
        emoji, style = BUTTON_LOOK[key]
        return {"text": f"{emoji} {ASSETS[key][0]}", "style": style}
    return {"keyboard": [[btn("EURUSD")],
                         [btn("GBPUSD"), btn("USDJPY")],
                         [btn("AUDUSD"), btn("USDCAD")]],
            "resize_keyboard": True, "is_persistent": True}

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

WELCOME = "\U0001f4ca <b>VHABUK SIGNAL</b>\nTap an asset \U0001f447"

def handle_update(u):
    if "callback_query" in u:
        cq = u["callback_query"]
        chat_id = cq["message"]["chat"]["id"]
        data = cq.get("data", "")
        try:
            tg("answerCallbackQuery", {"callback_query_id": cq["id"], "text": "Checking..."})
        except Exception:
            pass
        if data.startswith("sig:"):
            send_signal(chat_id, data[4:])
        return
    msg = u.get("message") or {}
    chat_id = (msg.get("chat") or {}).get("id")
    text = (msg.get("text") or "").strip()
    if not chat_id:
        return
    if text.startswith("/start") or text.startswith("/signal"):
        record_user(msg.get("from") or {})
        tg("sendMessage", {"chat_id": chat_id, "text": WELCOME, "parse_mode": "HTML",
                           "reply_markup": menu_keyboard()})
        return
    clean = "".join(ch for ch in text.upper() if ch.isalpha() or ch == "/")
    for key in ORDER:
        if clean == ASSETS[key][0]:
            send_signal(chat_id, key)
            return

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
