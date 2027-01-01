#!/usr/bin/env python3
"""VHABUK Signal Bot by Rafsan — real market only, no OTC.
Stdlib only. Token from BOT_TOKEN env var. Health server on PORT.
Signal logic mirrors VHABUK-Indicator.pine, threshold score>=3, diff>=2.
"""
import os, json, time, threading, urllib.request, urllib.parse, secrets, string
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
    "EURUSD": ("\U0001f1ea\U0001f1fa\U0001f1fa\U0001f1f8", "success"),   # EU US
    "GBPUSD": ("\U0001f1ec\U0001f1e7\U0001f1fa\U0001f1f8", "primary"),   # GB US
    "USDJPY": ("\U0001f1fa\U0001f1f8\U0001f1ef\U0001f1f5", "danger"),    # US JP
    "AUDUSD": ("\U0001f1e6\U0001f1fa\U0001f1fa\U0001f1f8", "primary"),   # AU US
    "USDCAD": ("\U0001f1fa\U0001f1f8\U0001f1e8\U0001f1e6", "danger"),    # US CA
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
                f"Market closed \u00b7 \U0001f4b5 {fmt_price(key, candles[-1][4])} \u00b7 \U0001f550 {last_time}\n"
                f"\U0001f513 {opens_line(now, stale_only=not closed_now)}")
    r = vhabuk(candles)
    candle_time = datetime.fromtimestamp(r["candle_ts"], DHAKA).strftime("%I:%M %p")
    emoji = "\U0001f7e2" if r["signal"].startswith("UP") else "\U0001f534" if r["signal"].startswith("DOWN") else "\U0001f7e1"
    return (f"\U0001f4ca <b>{label}</b>\n"
            f"{emoji} Next candle: <b>{r['signal']}</b>\n"
            f"\U0001f4b5 Price: <b>{fmt_price(key, r['price'])}</b> \u00b7 \U0001f550 {candle_time}")

def send_signal(chat_id, key, user=None):
    def final():
        try:
            return signal_message(key)
        except Exception:
            return "\u26a0\ufe0f Try again in a moment."
    animated_send(chat_id, final, reply_markup=menu_keyboard(user),
                  mid="\U0001f4ca Analysing...")

# ── Telegram ─────────────────────────────────────────────────────────────
def tg(method, payload):
    url = f"https://api.telegram.org/bot{TOKEN}/{method}"
    req = urllib.request.Request(url, data=json.dumps(payload).encode(),
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=35) as r:
        return json.loads(r.read().decode())

def _tg_safe(method, payload):
    try:
        return tg(method, payload)
    except Exception as e:
        print(method, "error:", e)
        return None

def animated_send(chat_id, final, reply_markup=None, mid="\U0001f4ca Analysing..."):
    """Text animation: typing -> '⏳ Loading...' -> mid -> final text,
    editing the same message. `final` may be a string or a callable
    (computed while 'Analysing...' shows). Total added delay ~0.7s.
    A reply keyboard rides on the Loading message (edits can't set one);
    an inline keyboard is attached on the final edit. If editing fails,
    the final text is sent as a new message."""
    _tg_safe("sendChatAction", {"chat_id": chat_id, "action": "typing"})
    loading = {"chat_id": chat_id, "text": "\u23f3 Loading..."}
    inline = None
    if reply_markup:
        if "inline_keyboard" in reply_markup:
            inline = reply_markup
        else:
            loading["reply_markup"] = reply_markup
    sent = _tg_safe("sendMessage", loading)
    msg_id = ((sent or {}).get("result") or {}).get("message_id")
    if not msg_id:
        text = final() if callable(final) else final
        payload = {"chat_id": chat_id, "text": text, "parse_mode": "HTML"}
        if reply_markup:
            payload["reply_markup"] = reply_markup
        return _tg_safe("sendMessage", payload)
    time.sleep(0.35)
    _tg_safe("editMessageText", {"chat_id": chat_id, "message_id": msg_id,
                                 "text": mid})
    text = final() if callable(final) else final
    time.sleep(0.35)
    edit = {"chat_id": chat_id, "message_id": msg_id, "text": text,
            "parse_mode": "HTML"}
    if inline:
        edit["reply_markup"] = inline
    if _tg_safe("editMessageText", edit) is None:
        payload = {"chat_id": chat_id, "text": text, "parse_mode": "HTML"}
        if reply_markup:
            payload["reply_markup"] = reply_markup
        return _tg_safe("sendMessage", payload)
    return sent

def menu_keyboard(user=None):
    def btn(key):
        emoji, style = BUTTON_LOOK[key]
        return {"text": f"{emoji} {ASSETS[key][0]}", "style": style}
    rows = [[btn("EURUSD")],
            [btn("GBPUSD"), btn("USDJPY")],
            [btn("AUDUSD"), btn("USDCAD")]]
    if user and is_owner(user):
        rows.append([{"text": "\U0001f451 ADMIN PANEL", "style": "primary"}])
    return {"keyboard": rows, "resize_keyboard": True, "is_persistent": True}

def admin_keyboard():
    return {"keyboard": [
        [{"text": "\u2705 USER APPROVAL", "style": "success"}],
        [{"text": "\U0001f465 TOTAL USERS", "style": "primary"},
         {"text": "\u270f\ufe0f EDIT TEXT", "style": "danger"}],
        [{"text": "\U0001f50d SEARCH KEY", "style": "primary"},
         {"text": "\U0001f511 LICENSE KEYS", "style": "danger"}],
        [{"text": "\U0001f519 BACK", "style": "success"}]],
        "resize_keyboard": True, "is_persistent": True}

def record_user(user):
    try:
        try:
            users = json.load(open("users.json"))
        except Exception:
            users = {}
        uid = str(user.get("id"))
        old = users.get(uid) or {}
        users[uid] = {"name": user.get("first_name", "") or old.get("name", ""),
                      "username": user.get("username", "") or old.get("username", ""),
                      "first_seen": old.get("first_seen") or datetime.now(DHAKA).isoformat()}
        json.dump(users, open("users.json", "w"), indent=1)
    except Exception as e:
        print("users.json error:", e)


# ── Owner approval + license keys ────────────────────────────────────────
OWNER_USERNAME = "regular_facebook"
OWNER_ID_ENV = os.environ.get("OWNER_ID", "").strip()
def _load(fn, default):
    try: return json.load(open(fn))
    except Exception: return default
def _save(fn, data):
    try: json.dump(data, open(fn, "w"), indent=1)
    except Exception as e: print(fn, "error:", e)
def is_owner(user):
    if not user: return False
    if (user.get("username") or "").lower() == OWNER_USERNAME: return True
    return bool(OWNER_ID_ENV and str(user.get("id")) == OWNER_ID_ENV)
def owner_chat_id():
    if OWNER_ID_ENV: return int(OWNER_ID_ENV)
    return _load("owner.json", {}).get("chat_id")
def remember_owner(user, chat_id):
    if is_owner(user):
        _save("owner.json", {"chat_id": chat_id, "id": user.get("id")})
        flush_pending()
def approved_users(): return _load("approved.json", {})
def is_approved(user):
    return is_owner(user) or str((user or {}).get("id")) in approved_users()
def approve_user(uid, info=None):
    a = approved_users()
    merged = dict(a.get(str(uid)) or {}); merged.update(info or {})
    a[str(uid)] = merged; _save("approved.json", a)
    pend = _load("pending.json", {}); pend.pop(str(uid), None); _save("pending.json", pend)
    keys = load_keys()
    for v in keys.values():
        if str(v.get("uid") or "") == str(uid) and not v.get("used"):
            v["used"] = True
            if merged.get("name"): v["name"] = merged["name"]
            if merged.get("username"): v["username"] = merged["username"]
    _save("keys.json", keys)
def request_approval(user, chat_id):
    uid = str(user.get("id"))
    pend = _load("pending.json", {})
    already = uid in pend
    pend[uid] = {"name": user.get("first_name",""), "username": user.get("username",""), "chat_id": chat_id}
    _save("pending.json", pend)
    key = user_license_key(uid)
    keys = load_keys()
    if key in keys:
        keys[key].update({"name": user.get("first_name",""), "username": user.get("username","")})
        _save("keys.json", keys)
    tg("sendMessage", {"chat_id": chat_id, "parse_mode": "HTML",
                       "text": waiting_text(key)})
    if not already:
        notify_owner(user)
def notify_owner(user):
    oc = owner_chat_id()
    if not oc: return
    uid = user.get("id"); un = user.get("username")
    key = user_license_key(uid)
    txt = (f"\U0001f514 <b>New user</b>\n{user.get('first_name','')} "
           f"{('@'+un) if un else ''}\nID: <code>{uid}</code>\n"
           f"\U0001f511 Key: <code>{key}</code>")
    kb = {"inline_keyboard": [[
        {"text": "\u2705 APPROVE", "callback_data": f"approve:{uid}", "style": "success"},
        {"text": "\u274c REJECT", "callback_data": f"reject:{uid}", "style": "danger"}]]}
    try: tg("sendMessage", {"chat_id": oc, "text": txt, "parse_mode": "HTML", "reply_markup": kb})
    except Exception as e: print("notify owner error:", e)
def flush_pending():
    for uid, info in list(_load("pending.json", {}).items()):
        notify_owner({"id": int(uid), "first_name": info.get("name",""), "username": info.get("username","")})
def make_key():
    part = lambda: "".join(secrets.choice(string.ascii_uppercase + string.digits) for _ in range(4))
    return f"VHABUK-{part()}-{part()}"
def load_keys():
    """keys.json: {key: {"uid": str|None}}. Legacy list = unbound keys."""
    raw = _load("keys.json", {})
    if isinstance(raw, list):
        return {k: {"uid": None} for k in raw}
    if isinstance(raw, dict):
        return {k: (v if isinstance(v, dict) else {"uid": v}) for k, v in raw.items()}
    return {}
def user_license_key(uid):
    """Existing unused key bound to uid, else create+store one. Same key resent."""
    keys = load_keys()
    for k, v in keys.items():
        if str(v.get("uid") or "") == str(uid) and not v.get("used") and not v.get("rejected"):
            return k
    k = make_key()
    while k in keys:
        k = make_key()
    keys[k] = {"uid": str(uid)}
    _save("keys.json", keys)
    return k
def try_key(user, chat_id, text):
    key = text.strip().upper()
    if not key.startswith("VHABUK-"): return False
    keys = load_keys()
    entry = keys.get(key)
    bound = str(entry.get("uid") or "") if entry else ""
    if entry is not None and not entry.get("used") and not entry.get("rejected") and (not bound or bound == str(user.get("id"))):
        entry.update({"uid": str(user.get("id")), "used": True,
                      "name": user.get("first_name",""), "username": user.get("username","")})
        keys[key] = entry; _save("keys.json", keys)
        approve_user(user.get("id"), {"name": user.get("first_name",""), "username": user.get("username",""), "via": "key"})
        tg("sendMessage", {"chat_id": chat_id, "text": "\u2705 Approved! /start", "reply_markup": menu_keyboard()})
    else:
        tg("sendMessage", {"chat_id": chat_id, "text": "\u274c Invalid key"})
    return True
def search_key(chat_id, text):
    key = text.strip().upper()
    entry = load_keys().get(key)
    if entry is None:
        tg("sendMessage", {"chat_id": chat_id, "text": "\u274c Key not found"})
        return
    uid = str(entry.get("uid") or "")
    pend = _load("pending.json", {}); appr = approved_users()
    info = appr.get(uid) or pend.get(uid) or entry
    name = info.get("name") or entry.get("name", "")
    un = info.get("username") or entry.get("username", "")
    if uid and uid in appr: status = "\u2705 Approved"
    elif uid and uid in pend: status = "\u23f3 Pending"
    elif entry.get("rejected"): status = "\u274c Rejected"
    elif entry.get("used"): status = "\u2705 Approved (key used)"
    elif uid: status = "\u23f3 Pending"
    else: status = "\U0001f511 Unused (no user yet)"
    txt = (f"\U0001f464 <b>{name or 'Unknown'}</b>\n"
           f"{('@'+un) if un else 'No username'}\n"
           f"ID: <code>{uid or '-'}</code>\n"
           f"Status: {status}\n"
           f"\U0001f511 Key: <code>{key}</code>")
    tg("sendMessage", {"chat_id": chat_id, "text": txt, "parse_mode": "HTML"})

WELCOME = "\U0001f4ca <b>VHABUK SIGNAL</b>\nTap an asset \U0001f447"
DEFAULT_TEXTS = {"welcome": WELCOME,
                 "waiting": "\u23f3 Waiting for owner approval\n\U0001f511 Your license key: <code>{key}</code>\nSend this key to activate."}
def get_text(name):
    t = _load("texts.json", {})
    return (t.get(name) if isinstance(t, dict) else None) or DEFAULT_TEXTS[name]
def set_text(name, value):
    t = _load("texts.json", {})
    if not isinstance(t, dict): t = {}
    t[name] = value; _save("texts.json", t)
def waiting_text(key):
    t = get_text("waiting")
    if "{key}" in t: return t.replace("{key}", key)
    return t + f"\n\U0001f511 Your license key: <code>{key}</code>"
def admin_state():
    d = _load("admin_state.json", {})
    return d if isinstance(d, dict) else {}
def set_admin_state(action=None):
    _save("admin_state.json", {"action": action} if action else {})
def all_users():
    users = {}
    for src in (_load("users.json", {}), _load("pending.json", {}), approved_users()):
        if isinstance(src, dict):
            for uid, info in src.items():
                if isinstance(info, dict):
                    cur = users.setdefault(str(uid), {})
                    for k in ("name", "username"):
                        if info.get(k): cur[k] = info[k]
    return users
def total_users_text():
    users = all_users(); appr = approved_users(); pend = _load("pending.json", {})
    lines = [f"\U0001f465 <b>Total users: {len(users)}</b>",
             f"\u2705 Approved: {len(appr)} \u00b7 \u23f3 Pending: {len(pend)}", ""]
    for uid, info in users.items():
        status = "\u2705 Approved" if uid in appr else "\u23f3 Pending" if uid in pend else "\U0001f441 Seen"
        un = info.get("username", "")
        lines.append(f"{info.get('name','') or 'Unknown'} {('@'+un) if un else ''}\nUID: <code>{uid}</code> \u00b7 {status}")
    return "\n\n".join(lines)
def send_pending_list(chat_id):
    pend = _load("pending.json", {})
    if not pend:
        animated_send(chat_id, "\u2705 No pending users",
                      reply_markup=admin_keyboard(), mid="\U0001f50d Checking..."); return
    animated_send(chat_id, f"\u23f3 Pending: {len(pend)}",
                  reply_markup=admin_keyboard(), mid="\U0001f50d Checking...")
    for uid, info in pend.items():
        un = info.get("username", "")
        txt = (f"\U0001f464 <b>{info.get('name','') or 'Unknown'}</b> {('@'+un) if un else ''}\n"
               f"UID: <code>{uid}</code>\n\U0001f511 Key: <code>{user_license_key(uid)}</code>")
        kb = {"inline_keyboard": [[
            {"text": "\u2705 APPROVE", "callback_data": f"approve:{uid}", "style": "success"},
            {"text": "\u274c REJECT", "callback_data": f"reject:{uid}", "style": "danger"}]]}
        tg("sendMessage", {"chat_id": chat_id, "text": txt, "parse_mode": "HTML", "reply_markup": kb})
def send_license_keys(chat_id):
    unused = [k for k, v in load_keys().items() if not v.get("used") and not v.get("rejected")]
    txt = f"\U0001f511 Unused keys: {len(unused)}"
    if unused: txt += "\n" + "\n".join(f"<code>{k}</code>" for k in unused)
    txt += "\n\nTap below or send /key to generate a new key."
    kb = {"inline_keyboard": [[{"text": "\U0001f511 GENERATE NEW KEY", "callback_data": "genkey", "style": "success"}]]}
    animated_send(chat_id, txt, reply_markup=kb, mid="\U0001f50d Checking...")

def handle_update(u):
    if "callback_query" in u:
        cq = u["callback_query"]
        user = cq.get("from") or {}
        chat_id = cq["message"]["chat"]["id"]
        data = cq.get("data", "")
        remember_owner(user, chat_id)
        def answer(t):
            try: tg("answerCallbackQuery", {"callback_query_id": cq["id"], "text": t})
            except Exception: pass
        if data == "genkey" or data.startswith("edit:"):
            if not is_owner(user):
                answer("Owner only"); return
            if data == "genkey":
                keys = load_keys(); k = make_key()
                while k in keys: k = make_key()
                keys[k] = {"uid": None}; _save("keys.json", keys)
                answer("Key created")
                tg("sendMessage", {"chat_id": chat_id, "parse_mode": "HTML",
                                   "text": f"\U0001f511 <code>{k}</code>",
                                   "reply_markup": admin_keyboard()})
            else:
                which = data.split(":", 1)[1]
                if which not in ("welcome", "waiting"):
                    answer("Unknown"); return
                set_admin_state("edit_" + which)
                answer("Send new text")
                tg("sendMessage", {"chat_id": chat_id, "parse_mode": "HTML",
                                   "text": ("Current text:\n" + get_text(which) +
                                            "\n\n\u270f\ufe0f Now send the new text. /cancel to stop." +
                                            ("\nUse {key} where the license key should show." if which == "waiting" else "")),
                                   "reply_markup": admin_keyboard()})
            return
        if data.startswith(("approve:", "reject:")):
            if not is_owner(user):
                answer("Owner only"); return
            uid = data.split(":", 1)[1]
            pend = _load("pending.json", {}); info = pend.pop(uid, {}); _save("pending.json", pend)
            if data.startswith("approve:"):
                approve_user(uid, info)
                answer("Approved \u2705")
                try: tg("sendMessage", {"chat_id": int(uid), "text": "\u2705 Approved! /start", "reply_markup": menu_keyboard()})
                except Exception: pass
            else:
                keys = load_keys()
                for v in keys.values():
                    if str(v.get("uid") or "") == str(uid) and not v.get("used"):
                        v["rejected"] = True
                        if info.get("name"): v["name"] = info["name"]
                        if info.get("username"): v["username"] = info["username"]
                _save("keys.json", keys)
                answer("Rejected \u274c")
                try: tg("sendMessage", {"chat_id": int(uid), "text": "\u274c Rejected by owner"})
                except Exception: pass
            return
        answer("Checking...")
        if data.startswith("sig:"):
            if is_approved(user): send_signal(chat_id, data[4:], user)
            else: request_approval(user, chat_id)
        return
    msg = u.get("message") or {}
    user = msg.get("from") or {}
    chat_id = (msg.get("chat") or {}).get("id")
    text = (msg.get("text") or "").strip()
    if not chat_id:
        return
    remember_owner(user, chat_id)
    # owner commands / admin panel
    if is_owner(user):
        record_user(user)
        panel = {"\U0001f451 ADMIN PANEL", "\u2705 USER APPROVAL", "\U0001f465 TOTAL USERS",
                 "\u270f\ufe0f EDIT TEXT", "\U0001f50d SEARCH KEY", "\U0001f511 LICENSE KEYS",
                 "\U0001f519 BACK"}
        if text in panel:
            set_admin_state()
            if text == "\U0001f451 ADMIN PANEL":
                animated_send(chat_id, "\U0001f451 <b>ADMIN PANEL</b>",
                              reply_markup=admin_keyboard(), mid="\U0001f50d Opening...")
            elif text == "\U0001f519 BACK":
                animated_send(chat_id, lambda: get_text("welcome"),
                              reply_markup=menu_keyboard(user), mid="\U0001f50d Opening...")
            elif text == "\u2705 USER APPROVAL":
                send_pending_list(chat_id)
            elif text == "\U0001f465 TOTAL USERS":
                animated_send(chat_id, total_users_text,
                              reply_markup=admin_keyboard(), mid="\U0001f465 Counting...")
            elif text == "\u270f\ufe0f EDIT TEXT":
                kb = {"inline_keyboard": [[
                    {"text": "\U0001f44b Welcome text", "callback_data": "edit:welcome", "style": "primary"},
                    {"text": "\u23f3 Waiting text", "callback_data": "edit:waiting", "style": "danger"}]]}
                animated_send(chat_id, "\u270f\ufe0f Which text to edit?",
                              reply_markup=kb, mid="\U0001f50d Opening...")
            elif text == "\U0001f50d SEARCH KEY":
                set_admin_state("search")
                animated_send(chat_id, "\U0001f50d Send the license key:",
                              reply_markup=admin_keyboard(), mid="\U0001f50d Opening...")
            elif text == "\U0001f511 LICENSE KEYS":
                send_license_keys(chat_id)
            return
        action = admin_state().get("action")
        if action:
            if text == "/cancel":
                set_admin_state()
                tg("sendMessage", {"chat_id": chat_id, "text": "Cancelled",
                                   "reply_markup": admin_keyboard()})
                return
            if action == "search":
                set_admin_state(); search_key(chat_id, text); return
            if action in ("edit_welcome", "edit_waiting") and text and not text.startswith("/"):
                which = action[5:]; set_text(which, text); set_admin_state()
                tg("sendMessage", {"chat_id": chat_id, "parse_mode": "HTML",
                                   "text": "\u2705 Saved:\n" + get_text(which),
                                   "reply_markup": admin_keyboard()})
                return
        if text.startswith("/key") and not text.startswith("/keys"):
            keys = load_keys(); k = make_key()
            while k in keys: k = make_key()
            keys[k] = {"uid": None}; _save("keys.json", keys)
            tg("sendMessage", {"chat_id": chat_id, "text": f"\U0001f511 <code>{k}</code>", "parse_mode": "HTML"})
            return
        if text.startswith("/keys"):
            send_license_keys(chat_id); return
        if text.startswith("/search"):
            parts = text.split()
            if len(parts) > 1: search_key(chat_id, parts[1])
            else: tg("sendMessage", {"chat_id": chat_id, "text": "Usage: /search VHABUK-XXXX-XXXX"})
            return
        if text.strip().upper().startswith("VHABUK-"):
            search_key(chat_id, text)
            return
        if text.startswith("/users"):
            tg("sendMessage", {"chat_id": chat_id, "text": total_users_text(), "parse_mode": "HTML"})
            return
        if text.startswith("/remove"):
            parts = text.split()
            if len(parts) > 1:
                a = approved_users(); a.pop(parts[1], None); _save("approved.json", a)
                tg("sendMessage", {"chat_id": chat_id, "text": "\u2705 Removed " + parts[1]})
            return
        if text.startswith("/pending"):
            send_pending_list(chat_id); return
    if try_key(user, chat_id, text):
        return
    if text.startswith("/start") or text.startswith("/signal"):
        record_user(user)
        if is_approved(user):
            tg("sendMessage", {"chat_id": chat_id, "text": get_text("welcome"), "parse_mode": "HTML",
                               "reply_markup": menu_keyboard(user)})
        else:
            request_approval(user, chat_id)
        return
    clean = "".join(ch for ch in text.upper() if ch.isalpha() or ch == "/")
    for key in ORDER:
        if clean == ASSETS[key][0]:
            if is_approved(user): send_signal(chat_id, key, user)
            else: request_approval(user, chat_id)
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
