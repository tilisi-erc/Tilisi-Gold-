# TILISI GOLD BI v15.3
import os, base64, requests, json, time, sqlite3, secrets, jwt
from datetime import datetime, timedelta, timezone
from functools import wraps
from flask import Flask, jsonify, request, Response
from flask_cors import CORS
from werkzeug.security import generate_password_hash, check_password_hash
from collections import deque
from dotenv import load_dotenv

load_dotenv()
app = Flask(__name__)
CORS(app)
app.config['SECRET_KEY'] = os.getenv("JWT_SECRET", secrets.token_hex(32))
print("=== TILISI v15.3 GLASS FIXED LOADED ===")

FREE_TRIAL_MODE = True
FREE_LOGINS = 3
TILL_NUMBER = int(os.getenv("TILL_NUMBER", 6899566))
STORE_NUMBER = int(os.getenv("STORE_NUMBER", 9153470))
SHORTCODE = STORE_NUMBER
CONSUMER_KEY = os.getenv("MPESA_CONSUMER_KEY")
CONSUMER_SECRET = os.getenv("MPESA_CONSUMER_SECRET")
PASSKEY = os.getenv("MPESA_PASSKEY")
BASE_URL = os.getenv("MPESA_BASE_URL", "https://api.safaricom.co.ke")
CALLBACK_BASE = os.getenv("CALLBACK_BASE", "https://tilisi-gold-bi.onrender.com")
CALLBACK_URL = f"{CALLBACK_BASE}/api/callback"
C2B_CONFIRMATION_URL = f"{CALLBACK_BASE}/api/c2b/confirmation"
C2B_VALIDATION_URL = f"{CALLBACK_BASE}/api/c2b/validation"
GOLDAPI_KEY = os.getenv("GOLDAPI_KEY", "")

ALERTS_FILE = "tilisi_alerts.json"
FCM_FILE = "tilisi_fcm.json"
SUBS_FILE = "subs.json"
NOTIF_FILE = "notifications.json"
PRICE_ALERTS_FILE = "price_alerts.json"
LEVELS_FILE = "tilisi_levels.json"

def _load_json(path, default):
    try:
        if os.path.exists(path):
            with open(path) as f: return json.load(f)
    except Exception: pass
    return default

alerts_db = _load_json(ALERTS_FILE, [])
fcm_tokens = _load_json(FCM_FILE, [])
subs_db = _load_json(SUBS_FILE, [])
notif_db = _load_json(NOTIF_FILE, [])
price_alerts = _load_json(PRICE_ALERTS_FILE, [])
levels_store = _load_json(LEVELS_FILE, {})

price_history = deque(maxlen=500)
asia_data = {"date": "", "high": None, "low": None}
prev_day = levels_store.get("prev_day") or {"date": "", "high": None, "low": None}
curr_day = levels_store.get("curr_day") or {"date": "", "high": None, "low": None}
last_gold = {"price": None, "at": 0}
last_dxy = {"value": None, "at": 0}

def save_json(path, data):
    try:
        with open(path, 'w') as f: json.dump(data, f)
    except Exception: pass

def save_levels():
    save_json(LEVELS_FILE, {"prev_day": prev_day, "curr_day": curr_day})

def init_db():
    conn = sqlite3.connect('tilisi.db')
    c = conn.cursor()
    c.execute('''CREATE TABLE IF NOT EXISTS users
                 (id INTEGER PRIMARY KEY, phone TEXT UNIQUE, email TEXT,
                  password TEXT, created_at TEXT, subscription_until TEXT, is_active INTEGER DEFAULT 0, login_count INTEGER DEFAULT 0)''')
    c.execute('''CREATE TABLE IF NOT EXISTS payments
                 (id INTEGER PRIMARY KEY, user_id INTEGER, phone TEXT, amount INTEGER,
                  checkout_id TEXT, mpesa_receipt TEXT, status TEXT, created_at TEXT)''')
    conn.commit(); conn.close()
init_db()

def get_db():
    conn = sqlite3.connect('tilisi.db')
    conn.row_factory = sqlite3.Row
    return conn

def normalize_phone(raw):
    p = str(raw or "").replace("+", "").replace(" ", "")
    if p.startswith("0"): p = "254" + p[1:]
    elif not p.startswith("254"): p = "254" + p[-9:]
    return p

def broadcast_notification(phone, amount, receipt, days):
    global notif_db
    notif = {"id": int(time.time()*1000), "phone": phone, "amount": amount, "receipt": receipt, "days": days,
        "title": "Payment Received!", "body": f"KSH {amount} received for Till {TILL_NUMBER}. {days} days activated. Receipt: {receipt}",
        "timestamp": datetime.now(timezone.utc).isoformat(), "read": False}
    notif_db.append(notif)
    if len(notif_db) > 200: notif_db = notif_db[-200:]
    save_json(NOTIF_FILE, notif_db)

# ============ PRICE FEEDS - REAL ONLY ============
def _fetch_price_from_url(url, headers=None):
    r = requests.get(url, timeout=6, headers=headers or {})
    r.raise_for_status()
    p = float(r.json().get("price") or 0)
    return p if 1000 < p < 10000 else None

def get_gold_price():
    urls = ['https://api.gold-api.com/price/XAU']
    headers_list = [None]
    if GOLDAPI_KEY:
        urls.append('https://www.goldapi.io/api/XAU/USD')
        headers_list.append({"x-access-token": GOLDAPI_KEY})
    for url, headers in zip(urls, headers_list):
        try:
            p = _fetch_price_from_url(url, headers)
            if p:
                last_gold["price"] = p; last_gold["at"] = time.time(); return p
        except Exception: continue
    return None

def get_dxy():
    try:
        r = requests.get('https://api.exchangerate-api.com/v4/latest/USD', timeout=6).json()
        rates = r.get('rates') or {}
        eur_usd = 1.0 / float(rates["EUR"]); usd_jpy = float(rates["JPY"])
        gbp_usd = 1.0 / float(rates["GBP"]); usd_cad = float(rates["CAD"])
        usd_sek = float(rates["SEK"]); usd_chf = float(rates["CHF"])
        dxy = 50.14348112 * (eur_usd ** -0.576) * (usd_jpy ** 0.136) * (gbp_usd ** -0.119) * (usd_cad ** 0.091) * (usd_sek ** 0.042) * (usd_chf ** 0.036)
        if 80 < dxy < 130:
            last_dxy["value"] = dxy; last_dxy["at"] = time.time(); return dxy
    except Exception: pass
    return None

def ema(prices, period):
    if len(prices) < period: return None
    k = 2 / (period + 1); e = prices[0]
    for p in prices[1:]: e = p * k + e * (1 - k)
    return e

def rsi_from_prices(prices, period=14):
    if len(prices) < period + 1: return None
    gains, losses = [], []
    for i in range(1, len(prices)):
        d = prices[i] - prices[i-1]
        gains.append(max(d, 0)); losses.append(max(-d, 0))
    gains = gains[-period:]; losses = losses[-period:]
    avg_gain = sum(gains) / period; avg_loss = sum(losses) / period
    if avg_loss == 0: return 100.0 if avg_gain > 0 else 50.0
    return 100 - (100 / (1 + avg_gain / avg_loss))

def update_day_levels(price):
    global prev_day, curr_day
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    if curr_day.get("date") != today:
        if curr_day.get("date") and curr_day.get("high") is not None:
            prev_day = {"date": curr_day["date"], "high": curr_day["high"], "low": curr_day["low"]}
        curr_day = {"date": today, "high": price, "low": price}; save_levels()
    else:
        if curr_day.get("high") is None: curr_day = {"date": today, "high": price, "low": price}
        else:
            curr_day["high"] = max(curr_day["high"], price); curr_day["low"] = min(curr_day["low"], price)
        save_levels()
    return prev_day

def update_asia_range(price):
    eat_hour = (datetime.now(timezone.utc).hour + 3) % 24
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    global asia_data
    if asia_data["date"] != today: asia_data = {"date": today, "high": None, "low": None}
    if 1 <= eat_hour <= 9:
        if asia_data["high"] is None: asia_data["high"] = price; asia_data["low"] = price
        else:
            asia_data["high"] = max(asia_data["high"], price); asia_data["low"] = min(asia_data["low"], price)
    return asia_data["high"], asia_data["low"]

def _feed_down_response(reason):
    return {"engine_status": "FEED_DOWN", "engine_note": reason, "signal": "WAIT", "confidence": 0, "bos_up": False,
        "gold": last_gold["price"], "gold_stale_seconds": int(time.time() - last_gold["at"]) if last_gold["at"] else None,
        "dxy": last_dxy["value"], "rsi": None, "regime": "FEED_DOWN", "gates": {}, "score_buy": 0, "score_sell": 0,
        "notify_stage": "FEED_DOWN", "timestamp": f"{datetime.now(timezone.utc).strftime('%H:%M:%S')} / {(datetime.now(timezone.utc).hour + 3) % 24}:00 EAT",
        "ai_analyst": "FEED DOWN - Do not trade off this screen. Check MT5.", "invalidation": "Feed down",
        "bos_levels": {"high": None, "low": None, "buy_trigger": None, "sell_trigger": None}}

def v9_bos_engine(gold_price=None, dxy_val=None):
    if gold_price is None: gold_price = get_gold_price()
    if gold_price is None: return _feed_down_response("Gold price feed failed on all sources. Showing last good price only.")
    if dxy_val is None: dxy_val = get_dxy()
    price_history.append(float(gold_price)); prices = list(price_history)
    eat_hour = (datetime.now(timezone.utc).hour + 3) % 24
    asia_high, asia_low = update_asia_range(gold_price)
    pd = update_day_levels(gold_price); pdh = pd.get("high"); pdl = pd.get("low")
    if asia_high is None or asia_low is None:
        return {"engine_status": "SCANNING", "engine_note": "Asia range not formed yet",
            "bos_levels": {"high": None, "low": None, "buy_trigger": None, "sell_trigger": None},
            "signal": "WAIT", "confidence": 0, "bos_up": False, "gold": round(gold_price, 2),
            "dxy": round(dxy_val, 2) if dxy_val else None, "rsi": None, "regime": "SCANNING", "gates": {},
            "score_buy": 0, "score_sell": 0, "notify_stage": "SCANNING",
            "timestamp": f"{datetime.now(timezone.utc).strftime('%H:%M:%S')} / {eat_hour}:00 EAT",
            "ai_analyst": "Waiting for Asia range", "invalidation": "No BOS yet"}
    BOS_BUFFER = 5.0; bos_buy_level = asia_high + BOS_BUFFER; bos_sell_level = asia_low - BOS_BUFFER
    gates = {}
    if dxy_val is None: g1_buy, g1_sell, g1_note = "WAIT", "WAIT", "DXY feed down"
    elif dxy_val < 99.8: g1_buy, g1_sell, g1_note = "PASS", "FAIL", f"DXY {dxy_val:.2f}"
    elif dxy_val > 100.8: g1_buy, g1_sell, g1_note = "FAIL", "PASS", f"DXY {dxy_val:.2f}"
    else: g1_buy, g1_sell, g1_note = "WAIT", "WAIT", f"DXY {dxy_val:.2f}"
    gates['G1_DXY'] = {"buy_status": g1_buy, "sell_status": g1_sell, "weight": 0.30, "note": g1_note}
    ema50 = ema(prices, 50); ema200 = ema(prices, 200)
    if ema50 is None or ema200 is None: g2_buy, g2_sell, tn = "WAIT", "WAIT", f"Collecting history ({len(prices)}/200)"
    elif gold_price > ema50 > ema200: g2_buy, g2_sell, tn = "PASS", "FAIL", f"UP EMA50 {ema50:.0f} > EMA200 {ema200:.0f}"
    elif gold_price < ema50 < ema200: g2_buy, g2_sell, tn = "FAIL", "PASS", f"DOWN EMA50 {ema50:.0f} < EMA200 {ema200:.0f}"
    else: g2_buy, g2_sell, tn = "WAIT", "WAIT", f"RANGING EMA50 {ema50:.0f} EMA200 {ema200:.0f}"
    gates['G2_TREND'] = {"buy_status": g2_buy, "sell_status": g2_sell, "weight": 0.25, "note": tn}
    if 10 <= eat_hour <= 13: sess, g3b, g3s = f"London {eat_hour}:00", "PASS", "PASS"
    elif 15 <= eat_hour <= 18: sess, g3b, g3s = f"NY {eat_hour}:00", "PASS", "PASS"
    else: sess, g3b, g3s = f"Asia/Off {eat_hour}:00", "WAIT", "WAIT"
    gates['G3_SESSION'] = {"buy_status": g3b, "sell_status": g3s, "weight": 0.10, "note": sess}
    if pdl is None or pdh is None: g4b, g4s, liq = "WAIT", "WAIT", "No prev day yet"
    elif gold_price < pdl + 8: g4b, g4s, liq = "PASS", "WAIT", f"Near PDL {pdl:.0f}"
    elif gold_price > pdh - 8: g4b, g4s, liq = "WAIT", "PASS", f"Near PDH {pdh:.0f}"
    else: g4b, g4s, liq = "WAIT", "WAIT", f"Mid PDH {pdh:.0f} PDL {pdl:.0f}"
    gates['G4_LIQ'] = {"buy_status": g4b, "sell_status": g4s, "weight": 0.10, "note": liq}
    is_news = eat_hour in [15, 16]; g5 = "FAIL" if is_news else "PASS"
    gates['G5_NEWS'] = {"buy_status": g5, "sell_status": g5, "weight": 0.15, "blocking": True, "note": "RED NEWS window 15-16 EAT" if is_news else "No news block"}
    if pdh is not None and abs(gold_price - pdh) < 5: g6b, g6s, sr = "FAIL", "PASS", f"Res PDH {pdh:.0f}"
    elif pdl is not None and abs(gold_price - pdl) < 5: g6b, g6s, sr = "PASS", "FAIL", f"Sup PDL {pdl:.0f}"
    else: g6b, g6s, sr = "WAIT", "WAIT", "Mid"
    gates['G6_SR'] = {"buy_status": g6b, "sell_status": g6s, "weight": 0.05, "note": sr}
    rsi = rsi_from_prices(prices, 14)
    if rsi is None: g7b, g7s, rsi_note = "WAIT", "WAIT", f"Collecting RSI ({len(prices)}/15)"
    elif 30 <= rsi <= 55: g7b, g7s, rsi_note = "PASS", "WAIT", f"RSI {rsi:.0f}"
    elif rsi > 75: g7b, g7s, rsi_note = "FAIL", "WAIT", f"RSI {rsi:.0f} overbought"
    elif rsi < 30: g7b, g7s, rsi_note = "WAIT", "PASS", f"RSI {rsi:.0f} oversold"
    else: g7b, g7s, rsi_note = "WAIT", "WAIT", f"RSI {rsi:.0f}"
    gates['G7_RSI'] = {"buy_status": g7b, "sell_status": g7s, "weight": 0.05, "note": rsi_note}
    score_buy = sum(g['weight'] for g in gates.values() if g['buy_status'] == "PASS")
    score_sell = sum(g['weight'] for g in gates.values() if g['sell_status'] == "PASS")
    bos_type = None
    if gold_price > bos_buy_level: bos_type = "BUY"
    elif gold_price < bos_sell_level: bos_type = "SELL"
    if not bos_type:
        return {"engine_status": "SCANNING", "engine_note": f"Asia {asia_low:.1f}-{asia_high:.1f} Waiting BOS",
            "bos_levels": {"high": round(asia_high, 2), "low": round(asia_low, 2), "buy_trigger": round(bos_buy_level, 2), "sell_trigger": round(bos_sell_level, 2)},
            "signal": "WAIT", "confidence": int(max(score_buy, score_sell)*100), "bos_up": False, "gold": round(gold_price, 2),
            "dxy": round(dxy_val, 2) if dxy_val else None, "rsi": round(rsi, 1) if rsi else None,
            "regime": "SCANNING", "gates": gates, "score_buy": round(score_buy, 2), "score_sell": round(score_sell, 2),
            "notify_stage": "SCANNING", "timestamp": f"{datetime.now(timezone.utc).strftime('%H:%M:%S')} / {eat_hour}:00 EAT",
            "ai_analyst": f"IDLE ${asia_low:.0f}-${asia_high:.0f} Bull {int(score_buy*100)}% Bear {int(score_sell*100)}%",
            "invalidation": f"BUY <{bos_sell_level:.0f} | SELL >{bos_buy_level:.0f}"}
    if is_news: signal, conf, stage = "WAIT", 0, "BLOCKED_NEWS"
    elif bos_type == "BUY":
        if score_buy >= 0.70: signal, conf, stage = "BUY", int(score_buy*100), "CONFIRMED"
        elif score_buy >= 0.40: signal, conf, stage = "WAIT", int(score_buy*100), "WEAK_BOS"
        else: signal, conf, stage = "WAIT", int(score_buy*100), "BOS_UP"
    else:
        if score_sell >= 0.70: signal, conf, stage = "SELL", int(score_sell*100), "CONFIRMED"
        elif score_sell >= 0.40: signal, conf, stage = "WAIT", int(score_sell*100), "WEAK_BOS"
        else: signal, conf, stage = "WAIT", int(score_sell*100), "BOS_UP"
    return {"engine_status": f"BOS {bos_type} ACTIVE", "engine_note": f"BOS {bos_type} {gold_price:.1f}",
        "bos_levels": {"high": round(asia_high, 2), "low": round(asia_low, 2), "buy_trigger": round(bos_buy_level, 2), "sell_trigger": round(bos_sell_level, 2)},
        "bos_type": bos_type, "bos_up": True, "signal": signal, "confidence": conf, "gold": round(gold_price, 2),
        "dxy": round(dxy_val, 2) if dxy_val else None, "rsi": round(rsi, 1) if rsi else None,
        "regime": "TRENDING" if g2_buy == "PASS" or gates['G2_TREND']['sell_status'] == "PASS" else "RANGING",
        "notify_stage": stage, "score_buy": round(score_buy, 2), "score_sell": round(score_sell, 2), "gates": gates,
        "timestamp": f"{datetime.now(timezone.utc).strftime('%H:%M:%S')} / {eat_hour}:00 EAT",
        "ai_analyst": f"ENGINE {bos_type} Bull {int(score_buy*100)}% Bear {int(score_sell*100)}%",
        "invalidation": f"BUY <{bos_sell_level:.0f} | SELL >{bos_buy_level:.0f}"}

def create_token(user_id):
    return jwt.encode({"user_id": user_id, "exp": datetime.now(timezone.utc) + timedelta(days=7)}, app.config['SECRET_KEY'], algorithm="HS256")

def require_auth(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        token = request.headers.get('Authorization', '').replace('Bearer ', '')
        if not token: return jsonify({"error": "Login required"}), 401
        try:
            data = jwt.decode(token, app.config['SECRET_KEY'], algorithms=["HS256"]); request.user_id = data['user_id']
        except Exception: return jsonify({"error": "Invalid token"}), 401
        return f(*args, **kwargs)
    return decorated

def require_subscription(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if FREE_TRIAL_MODE: return f(*args, **kwargs)
        conn = get_db(); user = conn.execute("SELECT * FROM users WHERE id=?", (request.user_id,)).fetchone(); conn.close()
        if not user: return jsonify({"error": "No user"}), 401
        if (user['login_count'] or 0) <= FREE_LOGINS: return f(*args, **kwargs)
        if not user['subscription_until']: return jsonify({"error": "No subscription", "need_pay": True, "login_count": user['login_count']}), 402
        try:
            if datetime.fromisoformat(user['subscription_until']) < datetime.now(): return jsonify({"error": "Expired", "need_pay": True, "login_count": user['login_count']}), 402
        except Exception: return jsonify({"error": "No sub", "need_pay": True}), 402
        return f(*args, **kwargs)
    return decorated

def get_access_token():
    if not CONSUMER_KEY or not CONSUMER_SECRET: raise Exception("MPESA keys missing")
    b64_auth = base64.b64encode(f"{CONSUMER_KEY}:{CONSUMER_SECRET}".encode()).decode()
    r = requests.get(f"{BASE_URL}/oauth/v1/generate?grant_type=client_credentials", headers={"Authorization": f"Basic {b64_auth}"}, timeout=15)
    r.raise_for_status(); return r.json()["access_token"]

# ============ FRONTEND - GLASS FUTURISTIC + FEED_DOWN ============
INDEX_HTML = r"""<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>TILISI GOLD BI v15.3</title><style>
*{box-sizing:border-box}body{margin:0;font-family:system-ui,-apple-system,Segoe UI,Roboto,sans-serif;background:#05070f;color:#eef2ff;padding:14px}
.wrap{max-width:520px;margin:0 auto}.brand{display:flex;justify-content:space-between;align-items:center;margin-bottom:12px}
.brand b{font-size:20px;letter-spacing:.5px}.pill{font-size:11px;padding:5px 10px;border-radius:999px;background:rgba(255,255,255,.08);border:1px solid rgba(255,255,255,.14)}
.card{background:linear-gradient(145deg,rgba(255,255,255,.12),rgba(255,255,255,.04));border:1px solid rgba(255,255,255,.16);border-radius:20px;padding:16px;margin-bottom:12px;backdrop-filter:blur(12px);box-shadow:0 10px 30px rgba(0,0,0,.35)}
.card.feeddown{border-color:#ff5252;background:linear-gradient(145deg,rgba(255,82,82,.22),rgba(255,82,82,.05))}
.banner{display:none;background:#ff5252;color:#fff;border-radius:12px;padding:12px;text-align:center;font-weight:800;margin-bottom:12px}
.banner.show{display:block}.price{font-size:42px;font-weight:900;line-height:1}.muted{color:#9aa7c7;font-size:13px}
.row{display:flex;gap:10px}.row .card{flex:1}.big{font-size:26px;font-weight:800}.wait{color:#ffc107}.buy{color:#00e676}.sell{color:#ff5252}
.gate{display:flex;justify-content:space-between;align-items:center;padding:10px 0;border-bottom:1px solid rgba(255,255,255,.08);font-size:13px}
.badge{padding:4px 10px;border-radius:999px;font-size:11px;font-weight:800}.PASS{background:rgba(0,230,118,.18);color:#00e676}.FAIL{background:rgba(255,82,82,.18);color:#ff5252}.WAITB{background:rgba(255,193,7,.18);color:#ffc107}
button{width:100%;padding:13px;border:0;border-radius:14px;font-weight:900;font-size:15px;cursor:pointer}
button:disabled{opacity:.35;cursor:not-allowed}input{width:100%;padding:12px;border-radius:12px;border:1px solid rgba(255,255,255,.2);background:rgba(0,0,0,.3);color:#fff;margin-bottom:8px}
.small{font-size:12px;color:#9aa7c7}.gold{color:#ffd700}
</style></head><body><div class="wrap">
<div class="brand"><b>✦ TILISI <span class="gold">GOLD BI</span></b><span class="pill" id="clock">--:-- EAT</span></div>
<div class="banner" id="feedBanner">⚠️ FEED DOWN — CHECK MT5<br><span style="font-weight:400;font-size:12px">Do not trade off this screen. Price below is last good, NOT live.</span></div>
<div class="card" id="priceCard">
<div class="muted">XAUUSD • <span id="liveLabel">LIVE</span></div>
<div class="price" id="goldPrice">--</div>
<div class="muted" id="staleLine">Connecting…</div>
<div class="row" style="margin-top:12px"><div><div class="mu
