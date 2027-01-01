# TILISI GOLD BI v16.0
# Signal states: WAIT / BUY WATCH / SELL WATCH / BUY READY / SELL READY / BUY / SELL
# Colors: bg #05070f, gold #ffd700, BUY #00e676, SELL #ff5252, WAIT #ffc107
# Gates: G1 DXY, G2 TREND, G3 SESSION (permission), G4 LIQ (support), G5 NEWS (permission),
#        G6 SR (reference), G7 RSI, G8 YIELD, G9 SILVER (support), G10 SPX (support)
# Core confirmers: G1, G2, G8, G7 | Support: G4, G9, G10 | USOIL: watchlist only
# PDH / PDL are reference markers on the Volume Gate bar only.
# They are not gates and they do not affect scoring or the signal.
import os, base64, requests, json, time, sqlite3, secrets, jwt, threading, atexit, hmac, hashlib
from zoneinfo import ZoneInfo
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
print("=== TILISI v16.0 LOADED ===")

FREE_TRIAL_MODE = os.getenv("FREE_TRIAL_MODE", "false").lower() == "true"
FREE_LOGINS = 3  # legacy field, trial is now by days
TRIAL_DAYS = 3
C2B_SECRET = os.getenv("C2B_SECRET", "")
ADMIN_KEY = os.getenv("ADMIN_KEY", "")
NEWS_BLOCKS = [x.strip() for x in os.getenv("NEWS_BLOCKS", "").split(",") if x.strip()]  # "YYYY-MM-DD HH:MM" EAT
HOLIDAYS = os.getenv("MARKET_HOLIDAYS", "01-01,12-25").split(",")
TILL_NUMBER = int(os.getenv("TILL_NUMBER", 6899566))
STORE_NUMBER = int(os.getenv("STORE_NUMBER", 9153470))
SHORTCODE = STORE_NUMBER
CONSUMER_KEY = os.getenv("MPESA_CONSUMER_KEY")
CONSUMER_SECRET = os.getenv("MPESA_CONSUMER_SECRET")
PASSKEY = os.getenv("MPESA_PASSKEY")
BASE_URL = os.getenv("MPESA_BASE_URL", "https://api.safaricom.co.ke")
CALLBACK_BASE = os.getenv("CALLBACK_BASE") or os.getenv("CALL_BACK_BASE") or "https://tilisi-gold-bi.onrender.com"
CALLBACK_URL = f"{CALLBACK_BASE}/api/callback"
C2B_CONFIRMATION_URL = f"{CALLBACK_BASE}/api/c2b/confirmation?k={C2B_SECRET}"
C2B_VALIDATION_URL = f"{CALLBACK_BASE}/api/c2b/validation"
GOLDAPI_KEY = os.getenv("GOLDAPI_KEY", "")
NTFY_TOPIC = os.getenv("NTFY_TOPIC", "")

DATA_DIR = os.getenv("DATA_DIR", ".")
def _p(name): return os.path.join(DATA_DIR, name)
ALERTS_FILE = _p("tilisi_alerts.json"); FCM_FILE = _p("tilisi_fcm.json"); SUBS_FILE = _p("subs.json")
NOTIF_FILE = _p("notifications.json"); PRICE_ALERTS_FILE = _p("price_alerts.json")
LEVELS_FILE = _p("tilisi_levels.json"); STATE_FILE = _p("tilisi_state.json")
DB_FILE = _p("tilisi.db")
UA = {"User-Agent": "Mozilla/5.0 (Tilisi-Gold-BI/16.0)"}

def _load_json(path, default):
    try:
        if os.path.exists(path):
            with open(path) as f: return json.load(f)
    except Exception: pass
    return default

alerts_db = _load_json(ALERTS_FILE, []); fcm_tokens = _load_json(FCM_FILE, [])
subs_db = _load_json(SUBS_FILE, {}); notif_db = _load_json(NOTIF_FILE, [])
price_alerts = _load_json(PRICE_ALERTS_FILE, []); levels_store = _load_json(LEVELS_FILE, {})
_state = _load_json(STATE_FILE, {})
price_history = deque(_state.get("price_history", []), maxlen=500)
asia_data = _state.get("asia_data") or {"date": "", "high": None, "low": None}
sessions_data = _state.get("sessions_data") or {
    "sydney": {"date": "", "high": None, "low": None},
    "asia": {"date": "", "high": None, "low": None},
    "london": {"date": "", "high": None, "low": None},
    "ny": {"date": "", "high": None, "low": None},
}
prev_day = levels_store.get("prev_day") or {"date": "", "high": None, "low": None}
curr_day = levels_store.get("curr_day") or {"date": "", "high": None, "low": None}
last_gold = _state.get("last_gold") or {"price": None, "at": 0, "source": None}
last_dxy = _state.get("last_dxy") or {"value": None, "at": 0, "change_pct": None, "source": None}
gold_day_open = _state.get("gold_day_open") or {"date": "", "price": None}
dxy_day_open = _state.get("dxy_day_open") or {"date": "", "price": None}
feed_status = {}; _last_bos_key = {"key": None}; _state_lock = threading.Lock()
_market_cache = {}

def save_json(path, data):
    try:
        tmp = f"{path}.{threading.get_ident()}.tmp"
        with open(tmp, 'w') as f: json.dump(data, f)
        os.replace(tmp, path)
    except Exception as e: print(f"SAVE FAIL {path} {e}")
def save_levels(): save_json(LEVELS_FILE, {"prev_day": prev_day, "curr_day": curr_day})
def save_state():
    with _state_lock:
        save_json(STATE_FILE, {"price_history": list(price_history), "asia_data": asia_data,
            "sessions_data": sessions_data, "last_gold": last_gold, "last_dxy": last_dxy,
            "gold_day_open": gold_day_open, "dxy_day_open": dxy_day_open,
            "last_history_at": _state.get("last_history_at", 0)})
atexit.register(save_state)

def init_db():
    conn = sqlite3.connect(DB_FILE); c = conn.cursor()
    c.execute('''CREATE TABLE IF NOT EXISTS users (id INTEGER PRIMARY KEY, phone TEXT UNIQUE, email TEXT, password TEXT, created_at TEXT, subscription_until TEXT, is_active INTEGER DEFAULT 0, login_count INTEGER DEFAULT 0)''')
    c.execute('''CREATE TABLE IF NOT EXISTS payments (id INTEGER PRIMARY KEY, user_id INTEGER, phone TEXT, amount INTEGER, checkout_id TEXT, mpesa_receipt TEXT, status TEXT, created_at TEXT)''')
    conn.commit(); conn.close()
init_db()
def get_db():
    conn = sqlite3.connect(DB_FILE); conn.row_factory = sqlite3.Row; return conn
def normalize_phone(raw):
    p = str(raw or "").replace("+", "").replace(" ", "")
    if p.startswith("0"): p = "254" + p[1:]
    elif not p.startswith("254"): p = "254" + p[-9:]
    return p
def broadcast_notification(phone, amount, receipt, days):
    global notif_db
    notif_db.append({"id": int(time.time()*1000), "phone": phone, "amount": amount, "receipt": receipt, "days": days, "title": "Payment Received!", "body": f"KSH {amount} received. {days} days. Receipt: {receipt}", "timestamp": datetime.now(timezone.utc).isoformat(), "read": False})
    if len(notif_db) > 200: notif_db = notif_db[-200:]
    save_json(NOTIF_FILE, notif_db)

push_error = {"msg": ""}
TG_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
TG_CHAT = os.getenv("TELEGRAM_CHAT_ID", "").strip()
USE_TG = bool(TG_TOKEN and TG_CHAT)

def push_ready(): return USE_TG or bool(NTFY_TOPIC)

def send_telegram(title, msg):
    try:
        r = requests.post(f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage", json={"chat_id": TG_CHAT, "text": f"{title}\n{msg}"}, timeout=8)
        if r.ok: return True
        push_error["msg"] = f"Telegram rejected it: {r.status_code} {r.json().get('description','')[:120]}"
    except Exception as e: push_error["msg"] = f"Telegram unreachable: {type(e).__name__}"  # never print the URL, it holds the token
    print(push_error["msg"]); return False

def send_push(title, msg, topic=None):
    """Sends to both channels; True if at least one accepts. push_error lists any failure."""
    errors = []; ok = False
    for name, ready, send in (("Telegram", USE_TG, lambda: send_telegram(title, msg)), ("ntfy", bool(NTFY_TOPIC), lambda: send_ntfy(title, msg, topic))):
        if not ready: continue
        if send(): ok = True; errors.append(f"{name}: sent")
        else: errors.append(push_error["msg"])
    push_error["msg"] = " | ".join(errors) or "No alert channel set up in Render."
    return ok

def send_ntfy(title, msg, topic=None):
    if not NTFY_TOPIC: push_error["msg"] = "NTFY_TOPIC not set in Render."; return False
    try:
        r = requests.post(f"https://ntfy.sh/{topic or NTFY_TOPIC}", data=msg.encode("utf-8"),
            headers={"Title": title, "Priority": "high", "Tags": "gold", "User-Agent": UA["User-Agent"]}, timeout=8)
        if r.ok: return True
        push_error["msg"] = f"ntfy rejected it: {r.status_code} {r.text[:120]}"
    except Exception as e: push_error["msg"] = f"ntfy unreachable: {str(e)[:120]}"
    print(push_error["msg"]); return False

def user_topic(uid):
    return f"{NTFY_TOPIC}-{hmac.new(app.config['SECRET_KEY'].encode(), str(uid).encode(), hashlib.sha256).hexdigest()[:10]}" if NTFY_TOPIC else ""

# ---------------------------------------------------------------- feeds
def _stamp(): return (datetime.now(timezone.utc) + timedelta(hours=3)).strftime("%H:%M:%S")
def _try(name, fn):
    try:
        p = fn()
        if p and 1000 < p < 10000: feed_status[name] = f"OK {p:.2f} @ {_stamp()}"; return p
        feed_status[name] = f"BAD {p} @ {_stamp()}"
    except Exception as e: feed_status[name] = f"FAIL {str(e)[:80]} @ {_stamp()}"
    return None
def _save_gold(p, src):
    if p != last_gold.get("price") or not last_gold.get("changed_at"): last_gold["changed_at"] = time.time()
    last_gold.update({"price": p, "at": time.time(), "source": src}); return p
def get_gold_price():
    if GOLDAPI_KEY:
        p = _try("goldapi.io", lambda: float(requests.get('https://www.goldapi.io/api/XAU/USD', timeout=6, headers={"x-access-token": GOLDAPI_KEY, **UA}).json().get("price") or 0))
        if p: return _save_gold(p, "goldapi.io")
    p = _try("gold-api", lambda: float(requests.get('https://api.gold-api.com/price/XAU', timeout=6, headers=UA).json().get("price") or 0))
    if p: return _save_gold(p, "gold-api")
    def _gpo():
        d = requests.get('https://data-asg.goldprice.org/dbXRates/USD', timeout=6, headers=UA).json()
        return float(d["items"][0]["curr"])
    p = _try("goldprice.org", _gpo)
    if p: return _save_gold(p, "goldprice.org")
    def _ml():
        d = requests.get('https://api.metals.live/v1/spot', timeout=6, headers=UA).json()
        if isinstance(d, list) and d: return float(d[0].get("gold") or 0)
        return float(d.get("gold") or 0)
    p = _try("metals.live", _ml)
    if p: return _save_gold(p, "metals.live")
    return None

def get_yahoo(symbol):
    """Returns (price, change_pct_vs_previous_day), cached 60s, dropped after 15 min."""
    now = time.time(); hit = _market_cache.get(symbol)
    if hit and now - hit["at"] < 60: return hit["value"], hit["change_pct"]
    try:
        d = _chart(symbol, "1d", "5d"); meta = d["meta"]; off = meta.get("gmtoffset", 0)
        price = float(meta["regularMarketPrice"]); today = int((meta["regularMarketTime"] + off) // 86400)
        prev = [c for t, c in zip(d["timestamp"], d["indicators"]["quote"][0]["close"]) if c and int((t + off) // 86400) < today][-1]
        change = (price - prev) / prev * 100
        _market_cache[symbol] = {"value": price, "change_pct": change, "at": now}
        feed_status[symbol] = f"OK {price:.2f} @ {_stamp()}"; return price, change
    except Exception as e:
        feed_status[symbol] = f"FAIL {str(e)[:60]} @ {_stamp()}"
        return (hit["value"], hit["change_pct"]) if hit and now - hit["at"] < 900 else (None, None)

def _chart(symbol, interval, rng):
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}?interval={interval}&range={rng}"
    return requests.get(url, timeout=6, headers=UA).json()["chart"]["result"][0]

def market_closed():
    n = datetime.now(ZoneInfo("America/New_York")); d, h = n.weekday(), n.hour
    return (n.strftime("%m-%d") in HOLIDAYS or d == 5 or (d == 4 and h >= 17) or (d == 6 and h < 18) or h == 17)

_flow = {"at": 0, "data": None}
def get_flow():
    """Pressure and previous-day position, all from COMEX gold futures (estimate, display only)."""
    if time.time() - _flow["at"] < 60: return _flow["data"]
    _flow.update({"at": time.time(), "data": None})
    try:
        d = _chart("GC%3DF", "5m", "10d"); off = d["meta"].get("gmtoffset", 0); q = d["indicators"]["quote"][0]
        rows = [r for r in zip(d["timestamp"], q["open"], q["high"], q["low"], q["close"], q["volume"]) if None not in r]
        if time.time() - rows[-1][0] > 1800: return None
        day = lambda t: int((t + off) // 86400)
        last = rows[-1]; days = sorted({day(r[0]) for r in rows if day(r[0]) < day(last[0])})
        y = [r for r in rows if day(r[0]) == days[-1]]; hi = max(r[2] for r in y); lo = min(r[3] for r in y)
        up = sum(r[5] for r in rows[-48:] if r[4] > r[1]); dn = sum(r[5] for r in rows[-48:] if r[4] < r[1])
        _flow["data"] = {"buy_pct": round(up / (up + dn) * 100) if up + dn else None,
            "position": round((last[4] - lo) / (hi - lo) * 100) if hi > lo else None,
            "zone": "Above PDH" if last[4] > hi else "Below PDL" if last[4] < lo else "Inside range"}
    except Exception as e: feed_status["GC%3DF"] = f"FAIL {str(e)[:60]}"
    return _flow["data"]

def backfill_history(spot):
    stale = time.time() - _state.get("last_history_at", 0) > 1800
    if not stale and len(price_history) >= 200: return
    try:
        closes = [c for c in _chart("GC%3DF", "1m", "5d")["indicators"]["quote"][0]["close"] if c][-300:]
        if len(closes) < 200: return
        price_history.clear(); price_history.extend(c + spot - closes[-1] for c in closes)  # shift futures to spot
        _state["last_history_at"] = time.time()
    except Exception as e: print(f"BACKFILL FAIL {e}")

def _eat_today():
    return (datetime.now(timezone.utc) + timedelta(hours=3)).strftime("%Y-%m-%d")

def get_dxy():
    """Primary: Yahoo DX-Y.NYB. Fallback: computed from FX rates."""
    value, change_pct = get_yahoo("DX-Y.NYB")
    if value and 80 < value < 130:
        last_dxy.update({"value": value, "at": time.time(), "change_pct": change_pct, "source": "yahoo"})
        return value
    try:
        r = requests.get('https://api.exchangerate-api.com/v4/latest/USD', timeout=6, headers=UA).json(); rates = r.get('rates') or {}
        eur_usd = 1.0/float(rates["EUR"]); usd_jpy = float(rates["JPY"]); gbp_usd = 1.0/float(rates["GBP"])
        usd_cad = float(rates["CAD"]); usd_sek = float(rates["SEK"]); usd_chf = float(rates["CHF"])
        dxy = 50.14348112 * (eur_usd**-0.576)*(usd_jpy**0.136)*(gbp_usd**-0.119)*(usd_cad**0.091)*(usd_sek**0.042)*(usd_chf**0.036)
        if 80 < dxy < 130:
            today = _eat_today()
            if dxy_day_open.get("date") != today or not dxy_day_open.get("price"):
                dxy_day_open.update({"date": today, "price": dxy})
            change_pct = (dxy - dxy_day_open["price"]) / dxy_day_open["price"] * 100
            last_dxy.update({"value": dxy, "at": time.time(), "change_pct": change_pct, "source": "computed"})
            return dxy
    except Exception: pass
    return None

def get_watchlist():
    yld, yld_chg = get_yahoo("%5ETNX")
    if yld and yld > 20: yld = yld / 10.0
    silver, silver_chg = get_yahoo("SI%3DF")
    spx, spx_chg = get_yahoo("%5EGSPC")
    oil, oil_chg = get_yahoo("CL%3DF")
    def r2(v): return round(v, 2) if v is not None else None
    return {"us10y": r2(yld), "us10y_change": r2(yld_chg), "silver": r2(silver),
            "silver_change": r2(silver_chg), "spx": r2(spx), "spx_change": r2(spx_chg),
            "oil": r2(oil), "oil_change": r2(oil_chg)}

# ---------------------------------------------------------------- indicators / levels
def ema(prices, period):
    if len(prices) < period: return None
    k=2/(period+1); e=prices[0]
    for p in prices[1:]: e=p*k+e*(1-k)
    return e
def rsi_from_prices(prices, period=14):
    if len(prices) < period+1: return None
    gains=[]; losses=[]
    for i in range(1,len(prices)):
        d=prices[i]-prices[i-1]; gains.append(max(d,0)); losses.append(max(-d,0))
    gains=gains[-period:]; losses=losses[-period:]; ag=sum(gains)/period; al=sum(losses)/period
    if al==0: return 100.0 if ag>0 else 50.0
    return 100-(100/(1+ag/al))
def update_day_levels(price):
    global prev_day, curr_day
    today=_eat_today()
    if curr_day.get("date")!=today:
        if curr_day.get("date") and curr_day.get("high") is not None:
            prev_day={"date":curr_day["date"],"high":curr_day["high"],"low":curr_day["low"]}
        curr_day={"date":today,"high":price,"low":price}; save_levels()
    else:
        if curr_day.get("high") is None: curr_day={"date":today,"high":price,"low":price}
        else: curr_day["high"]=max(curr_day["high"],price); curr_day["low"]=min(curr_day["low"],price)
        save_levels()
    return prev_day

def session_for_eat_hour(h):
    if 10 <= h < 15: return "london"
    if 15 <= h < 24 or h == 0: return "ny"
    if 3 <= h < 10: return "asia"
    return "sydney"
def session_label(name, h):
    return {"sydney": f"Sydney {h}:00", "asia": f"Asia {h}:00",
            "london": f"London {h}:00", "ny": f"NY {h}:00"}.get(name, f"{name} {h}:00")
def _session_key(name, now_eat):
    starts = {"sydney": 1, "asia": 3, "london": 10, "ny": 15}
    start = now_eat.replace(hour=starts[name], minute=0, second=0, microsecond=0)
    if now_eat < start: start -= timedelta(days=1)
    return start.strftime("%Y-%m-%d")
def update_session_ranges(price, eat_hour):
    global asia_data
    now_eat = datetime.now(timezone.utc) + timedelta(hours=3)
    hours = {"sydney": range(1,10), "asia": range(3,12), "london": range(10,19), "ny": [*range(15,24), 0]}
    for s, hh in hours.items():
        if eat_hour not in hh: continue
        key=_session_key(s, now_eat); d=sessions_data.get(s) or {}
        if d.get("date")!=key or d.get("high") is None: d={"date":key,"high":price,"low":price,"first":time.time()}
        else: d["high"]=max(d["high"],price); d["low"]=min(d["low"],price)
        sessions_data[s]=d
        if s=="asia": asia_data=d
    save_state(); return sessions_data
def get_prev_session_range(eat_hour):
    """Most recent FINISHED session only, so the range never contains the current price."""
    now = datetime.now(timezone.utc) + timedelta(hours=3); done = []
    for s, (start, length) in {"sydney":(1,9), "asia":(3,9), "london":(10,9), "ny":(15,10)}.items():
        d = sessions_data.get(s) or {}
        if d.get("high") is None: continue
        end = datetime.strptime(d["date"], "%Y-%m-%d").replace(tzinfo=timezone.utc, hour=start) + timedelta(hours=length)
        # skip ranges too old or too narrow to be meaningful
        if timedelta(0) <= now - end < timedelta(hours=80) and d["high"] - d["low"] >= 1: done.append((end, s, d))
    if not done: return session_for_eat_hour(eat_hour), None, None
    _, s, d = max(done, key=lambda x: x[0]); return s, d["high"], d["low"]

# ---------------------------------------------------------------- engine
def _feed_down_response(reason, status="FEED_DOWN"):
    return {"engine_status":status,"engine_note":reason,"signal":"WAIT","confidence":0,"bos_up":False,"gauge_score":0,
        "gold":last_gold["price"],"gold_source":last_gold["source"],
        "gold_stale_seconds":int(time.time()-last_gold["at"]) if last_gold["at"] else None,
        "dxy":last_dxy["value"],"dxy_change":last_dxy.get("change_pct"),"rsi":None,"regime":"FEED_DOWN",
        "gates":{},"score_buy":0,"score_sell":0,"notify_stage":"FEED_DOWN","watchlist":get_watchlist(),
        "core_buy":0,"core_sell":0,"pdh":prev_day.get("high"),"pdl":prev_day.get("low"),"volume_gate":None,
        "timestamp":f"{datetime.now(timezone.utc).strftime('%H:%M:%S')} / {(datetime.now(timezone.utc).hour+3)%24}:00 EAT",
        "ai_analyst":reason,"invalidation":"No signal",
        "bos_levels":{"high":None,"low":None,"buy_trigger":None,"sell_trigger":None},
        "feed_status":feed_status,"ntfy_configured":push_ready(),"telegram":USE_TG}

def v9_bos_engine(gold_price=None, dxy_val=None):
    if gold_price is None: gold_price=get_gold_price()
    if market_closed(): return _feed_down_response("Market closed. No signals.", "CLOSED")
    if gold_price is None: return _feed_down_response("All gold feeds failed. Showing last good price only.")
    if time.time() - last_gold.get("changed_at", 0) > 300: return _feed_down_response("Price unchanged for 5 minutes. No signals.", "STALE")
    backfill_history(gold_price)
    if dxy_val is None: dxy_val=get_dxy()
    dxy_change = last_dxy.get("change_pct")
    # Append to history at most once per minute, so EMA/RSI are not tick noise.
    now_ts=time.time()
    if now_ts - _state.get("last_history_at", 0) >= 60:
        price_history.append(float(gold_price)); _state["last_history_at"]=now_ts
    prices=list(price_history)
    today=_eat_today()
    if gold_day_open.get("date")!=today or not gold_day_open.get("price"):
        gold_day_open.update({"date":today,"price":gold_price})
    gold_change_pct=get_yahoo("GC%3DF")[1]
    save_state()
    eat_hour=(datetime.now(timezone.utc).hour+3)%24
    update_session_ranges(gold_price, eat_hour)
    sess_name, range_high, range_low = get_prev_session_range(eat_hour)
    pd=update_day_levels(gold_price); pdh=pd.get("high"); pdl=pd.get("low")
    ema50=ema(prices,50); ema200=ema(prices,200)
    # Volume Gate reference level. Display only, never scored.
    volume_gate = ema50 if ema50 is not None else (
        (range_high+range_low)/2 if range_high is not None and range_low is not None else None)
    if range_high is None or range_low is None:
        return {"engine_status":"SCANNING","engine_note":"Session range forming",
            "bos_levels":{"high":None,"low":None,"buy_trigger":None,"sell_trigger":None},
            "signal":"WAIT","confidence":0,"bos_up":False,"gauge_score":0,"gold":round(gold_price,2),
            "gold_source":last_gold["source"],"dxy":round(dxy_val,2) if dxy_val else None,
            "dxy_change":round(dxy_change,2) if dxy_change is not None else None,"rsi":None,
            "regime":"SCANNING","gates":{},"score_buy":0,"score_sell":0,"notify_stage":"SCANNING",
            "watchlist":get_watchlist(),"core_buy":0,"core_sell":0,
            "pdh":round(pdh,2) if pdh else None,"pdl":round(pdl,2) if pdl else None,
            "volume_gate":round(volume_gate,2) if volume_gate else None,
            "timestamp":f"{datetime.now(timezone.utc).strftime('%H:%M:%S')} / {eat_hour}:00 EAT",
            "ai_analyst":"Waiting for session range","invalidation":"No BOS yet",
            "feed_status":feed_status,"ntfy_configured":push_ready(),"telegram":USE_TG,"session":sess_name}
    BOS_BUFFER=5.0; bos_buy_level=range_high+BOS_BUFFER; bos_sell_level=range_low-BOS_BUFFER; gates={}
    # G1 DXY - core confirmer. Level decides, direction shown in note.
    dxy_note = (f"DXY {dxy_val:.2f} ({dxy_change:+.2f}%)" if dxy_change is not None
                else f"DXY {dxy_val:.2f}") if dxy_val is not None else "DXY feed down"
    if dxy_val is None: g1_buy,g1_sell="WAIT","WAIT"
    elif dxy_val<106.0: g1_buy,g1_sell="PASS","FAIL"
    elif dxy_val>106.5: g1_buy,g1_sell="FAIL","PASS"
    else: g1_buy,g1_sell="WAIT","WAIT"
    gates['G1_DXY']={"buy_status":g1_buy,"sell_status":g1_sell,"weight":0.15,"note":dxy_note}
    # G2 TREND - core confirmer
    if ema50 is None or ema200 is None: g2_buy,g2_sell,tn="WAIT","WAIT",f"Collecting history ({len(prices)}/200)"
    elif gold_price>ema50>ema200: g2_buy,g2_sell,tn="PASS","FAIL",f"UP EMA50 {ema50:.0f} > EMA200 {ema200:.0f}"
    elif gold_price<ema50<ema200: g2_buy,g2_sell,tn="FAIL","PASS",f"DOWN EMA50 {ema50:.0f} < EMA200 {ema200:.0f}"
    else: g2_buy,g2_sell,tn="WAIT","WAIT",f"RANGING EMA50 {ema50:.0f} EMA200 {ema200:.0f}"
    gates['G2_TREND']={"buy_status":g2_buy,"sell_status":g2_sell,"weight":0.15,"note":tn}
    # G3 SESSION - permission only, does not score
    sess=session_label(session_for_eat_hour(eat_hour), eat_hour)
    gates['G3_SESSION']={"buy_status":"PASS","sell_status":"PASS","weight":0,"note":sess}
    # G4 LIQ - support
    if pdl is None or pdh is None: g4b,g4s,liq="WAIT","WAIT","No prev day yet"
    elif gold_price<pdl+8: g4b,g4s,liq="PASS","WAIT",f"Near PDL {pdl:.0f}"
    elif gold_price>pdh-8: g4b,g4s,liq="WAIT","PASS",f"Near PDH {pdh:.0f}"
    else: g4b,g4s,liq="WAIT","WAIT",f"Mid PDH {pdh:.0f} PDL {pdl:.0f}"
    gates['G4_LIQ']={"buy_status":g4b,"sell_status":g4s,"weight":0.10,"note":liq}
    # G5 NEWS - permission only, blocking
    now_eat=(datetime.now(timezone.utc)+timedelta(hours=3)).replace(tzinfo=None)
    is_news=eat_hour in [15,16]
    if NEWS_BLOCKS:
        is_news=False
        for x in NEWS_BLOCKS:
            try: is_news=is_news or abs((now_eat-datetime.strptime(x,"%Y-%m-%d %H:%M")).total_seconds())<=1800
            except ValueError: print(f"BAD NEWS_BLOCKS entry {x}")
    g5="FAIL" if is_news else "PASS"
    gates['G5_NEWS']={"buy_status":g5,"sell_status":g5,"weight":0,"blocking":True,
                      "note":"RED NEWS BLOCK" if is_news else "No news block"}
    # G6 SR - reference only, does not score
    if pdh is not None and abs(gold_price-pdh)<5: g6b,g6s,sr="FAIL","PASS",f"Res PDH {pdh:.0f}"
    elif pdl is not None and abs(gold_price-pdl)<5: g6b,g6s,sr="PASS","FAIL",f"Sup PDL {pdl:.0f}"
    else: g6b,g6s,sr="WAIT","WAIT","Mid"
    gates['G6_SR']={"buy_status":g6b,"sell_status":g6s,"weight":0,"note":sr}
    # G7 RSI - core confirmer. Extremes block chasing, they do not confirm.
    rsi=rsi_from_prices(prices,14)
    if rsi is None: g7b,g7s,rsi_note="WAIT","WAIT",f"Collecting RSI ({len(prices)}/15)"
    elif rsi>75: g7b,g7s,rsi_note="FAIL","WAIT",f"RSI {rsi:.0f} overbought"
    elif rsi<25: g7b,g7s,rsi_note="WAIT","FAIL",f"RSI {rsi:.0f} oversold"
    elif rsi>=55: g7b,g7s,rsi_note="PASS","FAIL",f"RSI {rsi:.0f}"
    elif rsi<=45: g7b,g7s,rsi_note="FAIL","PASS",f"RSI {rsi:.0f}"
    else: g7b,g7s,rsi_note="WAIT","WAIT",f"RSI {rsi:.0f}"
    gates['G7_RSI']={"buy_status":g7b,"sell_status":g7s,"weight":0.15,"note":rsi_note}
    wl=get_watchlist()
    # G8 YIELD - core confirmer
    yld=wl["us10y"]
    if yld is None: g8b,g8s,g8n="WAIT","WAIT","US10Y feed down"
    elif yld<5.00: g8b,g8s,g8n="PASS","FAIL",f"US10Y {yld:.2f}%"
    elif yld>5.05: g8b,g8s,g8n="FAIL","PASS",f"US10Y {yld:.2f}%"
    else: g8b,g8s,g8n="WAIT","WAIT",f"US10Y {yld:.2f}%"
    gates['G8_YIELD']={"buy_status":g8b,"sell_status":g8s,"weight":0.15,"note":g8n}
    # G9 SILVER - support. Silver leading gold confirms direction.
    sil_chg=wl["silver_change"]
    if sil_chg is None or gold_change_pct is None: g9b,g9s,g9n="WAIT","WAIT","Silver feed down"
    elif sil_chg>0 and sil_chg>gold_change_pct:
        g9b,g9s,g9n="PASS","FAIL",f"Silver {sil_chg:+.2f}% vs Gold {gold_change_pct:+.2f}%"
    elif sil_chg<0 and sil_chg<gold_change_pct:
        g9b,g9s,g9n="FAIL","PASS",f"Silver {sil_chg:+.2f}% vs Gold {gold_change_pct:+.2f}%"
    else: g9b,g9s,g9n="WAIT","WAIT",f"Silver {sil_chg:+.2f}% vs Gold {gold_change_pct:+.2f}%"
    gates['G9_SILVER']={"buy_status":g9b,"sell_status":g9s,"weight":0.10,"note":g9n}
    # G10 SPX - support, with DXY direction rule. Displayed last.
    spx_chg=wl["spx_change"]
    if spx_chg is None: g10b,g10s,g10n="WAIT","WAIT","SPX feed down"
    elif spx_chg <= -2.0: g10b,g10s,g10n="FAIL","PASS",f"SPX {spx_chg:+.2f}% liquidation"
    elif spx_chg >= 0.3: g10b,g10s,g10n="FAIL","PASS",f"SPX {spx_chg:+.2f}% risk-on"
    elif -1.5 <= spx_chg <= -0.3 and dxy_change is not None and dxy_change < 0:
        g10b,g10s,g10n="PASS","FAIL",f"SPX {spx_chg:+.2f}% DXY {dxy_change:+.2f}% safe haven"
    elif -1.5 <= spx_chg <= -0.3 and dxy_change is not None and dxy_change > 0:
        g10b,g10s,g10n="FAIL","PASS",f"SPX {spx_chg:+.2f}% DXY {dxy_change:+.2f}% cash bid"
    elif -1.5 <= spx_chg <= -0.3:
        g10b,g10s,g10n="WAIT","WAIT",f"SPX {spx_chg:+.2f}% DXY direction unknown"
    else: g10b,g10s,g10n="WAIT","WAIT",f"SPX {spx_chg:+.2f}%"
    gates['G10_SPX']={"buy_status":g10b,"sell_status":g10s,"weight":0.10,"note":g10n}

    # Scoring: core 4 x 15 + support 3 x 10 + BOS 10 = 100. No veto.
    # PDH, PDL and the Volume Gate are not part of scoring.
    CORE=['G1_DXY','G2_TREND','G8_YIELD','G7_RSI']
    SUPPORT=['G4_LIQ','G9_SILVER','G10_SPX']
    score_buy=sum(gates[k]['weight'] for k in CORE+SUPPORT if gates[k]['buy_status']=="PASS")
    score_sell=sum(gates[k]['weight'] for k in CORE+SUPPORT if gates[k]['sell_status']=="PASS")
    core_buy=sum(1 for k in CORE if gates[k]['buy_status']=="PASS")
    core_sell=sum(1 for k in CORE if gates[k]['sell_status']=="PASS")
    bos_type="BUY" if gold_price>bos_buy_level else "SELL" if gold_price<bos_sell_level else None
    bos_points=0.10 if bos_type=="BUY" else -0.10 if bos_type=="SELL" else 0
    gauge_score=int(round((score_buy-score_sell+bos_points)*100))
    conf_buy=int(round(score_buy/0.90*100)); conf_sell=int(round(score_sell/0.90*100))

    base={"bos_levels":{"high":round(range_high,2),"low":round(range_low,2),
            "buy_trigger":round(bos_buy_level,2),"sell_trigger":round(bos_sell_level,2)},
        "gauge_score":gauge_score,"gold":round(gold_price,2),"gold_source":last_gold["source"],
        "gold_change":round(gold_change_pct,2) if gold_change_pct is not None else None,
        "pdh":round(pdh,2) if pdh else None,"pdl":round(pdl,2) if pdl else None,
        "volume_gate":round(volume_gate,2) if volume_gate else None,
        "dxy":round(dxy_val,2) if dxy_val else None,
        "dxy_change":round(dxy_change,2) if dxy_change is not None else None,
        "rsi":round(rsi,1) if rsi else None,"gates":gates,
        "score_buy":round(score_buy,2),"score_sell":round(score_sell,2),
        "core_buy":core_buy,"core_sell":core_sell,"watchlist":wl,
        "timestamp":f"{datetime.now(timezone.utc).strftime('%H:%M:%S')} / {eat_hour}:00 EAT",
        "invalidation":f"BUY invalid <{bos_sell_level:.0f} | SELL invalid >{bos_buy_level:.0f}",
        "feed_status":feed_status,"ntfy_configured":push_ready(),"telegram":USE_TG,"session":sess_name}
    if is_news:
        return {**base,"engine_status":"BLOCKED","engine_note":"Red news block","signal":"WAIT",
                "confidence":0,"bos_up":bool(bos_type),"regime":"BLOCKED","notify_stage":"BLOCKED_NEWS",
                "ai_analyst":"News block active"}
    if ema200 is None or rsi is None or dxy_val is None or yld is None:
        return {**base,"engine_status":"WARMING_UP","engine_note":"Waiting for required data","signal":"WAIT","confidence":0,"gauge_score":0,
                "bos_up":False,"regime":"SCANNING","notify_stage":"SCANNING","ai_analyst":"Warming up"}
    if not bos_type:
        dist_buy=bos_buy_level-gold_price; dist_sell=gold_price-bos_sell_level
        if gauge_score<=-20:
            signal="SELL READY" if dist_sell<=3 else "SELL WATCH"
            stage="READY" if dist_sell<=3 else "WATCH"; conf=conf_sell
        elif gauge_score>=20:
            signal="BUY READY" if dist_buy<=3 else "BUY WATCH"
            stage="READY" if dist_buy<=3 else "WATCH"; conf=conf_buy
        else:
            signal,stage,conf="WAIT","SCANNING",max(conf_buy,conf_sell)
        return {**base,"engine_status":"SCANNING",
                "engine_note":f"{sess_name.upper()} {range_low:.1f}-{range_high:.1f} Waiting BOS",
                "signal":signal,"confidence":conf,"bos_up":False,"regime":"SCANNING","notify_stage":stage,
                "ai_analyst":f"IDLE ${range_low:.0f}-${range_high:.0f} Bull {conf_buy}% Bear {conf_sell}% Core BUY {core_buy}/4 SELL {core_sell}/4"}
    # BOS is the trigger, core confirmers decide strength.
    if bos_type=="BUY":
        if core_buy>=3: signal,conf,stage="BUY",conf_buy,"CONFIRMED"
        elif core_buy==2: signal,conf,stage="BUY READY",conf_buy,"WEAK_BOS"
        else: signal,conf,stage="BUY WATCH",conf_buy,"BOS_UP"
    else:
        if core_sell>=3: signal,conf,stage="SELL",conf_sell,"CONFIRMED"
        elif core_sell==2: signal,conf,stage="SELL READY",conf_sell,"WEAK_BOS"
        else: signal,conf,stage="SELL WATCH",conf_sell,"BOS_UP"
    return {**base,"engine_status":f"BOS {bos_type} ACTIVE",
            "engine_note":f"BOS {bos_type} {gold_price:.1f} Core {core_buy if bos_type=='BUY' else core_sell}/4",
            "bos_type":bos_type,"bos_up":True,"signal":signal,"confidence":conf,
            "regime":"TRENDING" if g2_buy=="PASS" or gates['G2_TREND']['sell_status']=="PASS" else "RANGING",
            "notify_stage":stage,
            "ai_analyst":f"ENGINE {bos_type} Bull {conf_buy}% Bear {conf_sell}% Core BUY {core_buy}/4 SELL {core_sell}/4"}

_engine_lock = threading.Lock(); _engine_cache = {"at": 0, "data": None}
def get_signal():
    with _engine_lock:
        if time.time() - _engine_cache["at"] >= 10:
            data = v9_bos_engine()
            data["flow"] = None if data["engine_status"] in ("FEED_DOWN","CLOSED","STALE") else get_flow()
            data["volume_gate"] = None
            _engine_cache.update({"at": time.time(), "data": data})
        return dict(_engine_cache["data"])

def alert_loop():
    while True:
        try:
            time.sleep(30)
            data=get_signal()  # runs even without ntfy, so history keeps building
            if data["engine_status"] in ("FEED_DOWN","CLOSED","STALE") or not push_ready(): continue
            price=data["gold"]
            for a in list(price_alerts):
                if abs(price-float(a.get('price',0)))<2 and send_push("TILISI ALERT", f"XAUUSD hit ${price:.2f}. Check MT5.", user_topic(a.get('user_id'))):
                    price_alerts.remove(a); save_json(PRICE_ALERTS_FILE,price_alerts)
            if data.get("signal") in ("BUY","SELL") and data.get("notify_stage")=="CONFIRMED":
                k=f"{data['signal']}-{data['bos_levels']['buy_trigger']}-{data['bos_levels']['sell_trigger']}"
                if k!=_last_bos_key["key"] and send_push(f"TILISI {data['signal']}", f"{data['signal']} CONFIRMED at ${price:.2f}"):
                    _last_bos_key["key"]=k
        except Exception as e: print(f"ALERT LOOP {e}")
threading.Thread(target=alert_loop, daemon=True).start()

# ---------------------------------------------------------------- auth / payments
def create_token(user_id):
    return jwt.encode({"user_id":user_id,"exp":datetime.now(timezone.utc)+timedelta(days=30)},
                      app.config['SECRET_KEY'],algorithm="HS256")
def require_auth(f):
    @wraps(f)
    def decorated(*args,**kwargs):
        token=request.headers.get('Authorization','').replace('Bearer ','')
        if not token: return jsonify({"error":"Login required"}),401
        try:
            data=jwt.decode(token,app.config['SECRET_KEY'],algorithms=["HS256"])
            request.user_id=data['user_id']
        except Exception: return jsonify({"error":"Invalid token"}),401
        return f(*args,**kwargs)
    return decorated
def has_access(user):
    if FREE_TRIAL_MODE: return True
    try:
        if datetime.now() < datetime.fromisoformat(user['created_at']) + timedelta(days=TRIAL_DAYS): return True
        return datetime.fromisoformat(user['subscription_until']) > datetime.now()
    except (TypeError, ValueError): return False

def require_subscription(f):
    @wraps(f)
    def decorated(*args,**kwargs):
        conn=get_db(); user=conn.execute("SELECT * FROM users WHERE id=?",(request.user_id,)).fetchone(); conn.close()
        if not user: return jsonify({"error":"Please log in again"}),401
        if not has_access(user): return jsonify({"error":"Trial ended","need_pay":True,"till":TILL_NUMBER}),402
        return f(*args,**kwargs)
    return decorated

_attempts = {}
def limited(key, limit=8, window=900):
    now=time.time(); hits=[t for t in _attempts.get(key,[]) if now-t<window]
    _attempts[key]=hits+[now]; return len(hits)>=limit
def get_access_token():
    if not CONSUMER_KEY or not CONSUMER_SECRET: raise Exception("MPESA keys missing")
    b64=base64.b64encode(f"{CONSUMER_KEY}:{CONSUMER_SECRET}".encode()).decode()
    r=requests.get(f"{BASE_URL}/oauth/v1/generate?grant_type=client_credentials",
                   headers={"Authorization":f"Basic {b64}",**UA},timeout=15)
    r.raise_for_status(); return r.json()["access_token"]

# ---------------------------------------------------------------- frontend
LOGIN_HTML = r"""<!DOCTYPE html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>TILISI - Login</title><style>
*{box-sizing:border-box}body{margin:0;font-family:system-ui,sans-serif;background:#05070f;color:#eef2ff;display:flex;min-height:100vh;align-items:center;justify-content:center;padding:16px}
.card{width:100%;max-width:380px;background:linear-gradient(145deg,rgba(255,255,255,.12),rgba(255,255,255,.04));border:1px solid rgba(255,255,255,.16);border-radius:20px;padding:24px;box-shadow:0 10px 30px rgba(0,0,0,.35)}
h1{margin:0 0 6px}.gold{color:#ffd700}
input{width:100%;padding:13px;border-radius:12px;border:1px solid rgba(255,255,255,.2);background:rgba(0,0,0,.35);color:#fff;margin:8px 0}
button{width:100%;padding:13px;border:0;border-radius:14px;font-weight:900;cursor:pointer;margin-top:8px}
.small{font-size:12px;color:#9aa7c7;text-align:center;margin-top:10px}
</style></head><body><div class="card"><h1>TILISI <span class="gold">GOLD BI</span></h1>
<p class="small">Login to enter the dashboard.</p>
<input id="phone" placeholder="Phone 07..."><input id="pass" type="password" placeholder="Password">
<button onclick="go('login')" style="background:#ffd700;color:#000">LOGIN</button>
<button onclick="go('register')" style="background:rgba(255,255,255,.12);color:#fff">REGISTER</button>
<div class="small" id="msg"></div><div class="small">3-day free trial</div></div>
<script>if(localStorage.getItem('tilisi_token'))location.href='/dashboard';
async function go(m){const phone=document.getElementById('phone').value;
const password=document.getElementById('pass').value;
const r=await fetch('/api/auth/'+m,{method:'POST',headers:{'Content-Type':'application/json'},
body:JSON.stringify({phone,password})});const d=await r.json();
if(d.token){localStorage.setItem('tilisi_token',d.token);location.href='/dashboard';}
else document.getElementById('msg').textContent=d.error||'Failed';}</script></body></html>"""

DASH_HTML = r"""<!DOCTYPE html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>TILISI Dashboard</title><style>
*{box-sizing:border-box}body{margin:0;font-family:system-ui,sans-serif;background:#05070f;color:#eef2ff;padding:14px 14px 86px}
.wrap{max-width:520px;margin:0 auto}
.brand{display:flex;justify-content:space-between;align-items:center}
.pill{font-size:11px;padding:5px 10px;border-radius:999px;background:rgba(255,255,255,.08);border:1px solid rgba(255,255,255,.14)}
.card{background:linear-gradient(145deg,rgba(255,255,255,.12),rgba(255,255,255,.04));border:1px solid rgba(255,255,255,.16);border-radius:20px;padding:16px;margin:12px 0;box-shadow:0 10px 30px rgba(0,0,0,.35)}
.card.feeddown{border-color:#ff5252}
.banner{display:none;background:#ff5252;color:#fff;border-radius:12px;padding:12px;text-align:center;font-weight:800;margin-top:12px}
.banner.show{display:block}
.page{display:none}.page.active{display:block}
.price{font-size:42px;font-weight:900}.muted{color:#9aa7c7;font-size:13px}.small{font-size:12px;color:#9aa7c7}
.row{display:flex;gap:14px;flex-wrap:wrap}.big{font-size:26px;font-weight:800}
.wait{color:#ffc107}.buy{color:#00e676}.sell{color:#ff5252}.gold{color:#ffd700}
button{padding:12px;border:0;border-radius:14px;font-weight:900;cursor:pointer}
.btn-buy{background:#00e676;color:#000;flex:1}.btn-wait{background:#ffc107;color:#000;flex:1}
.btn-sell{background:#ff5252;color:#fff;flex:1}
.btn-gold{background:#ffd700;color:#000;width:100%}
.btn-ghost{background:rgba(255,255,255,.12);color:#fff;width:100%}
.gate{display:flex;justify-content:space-between;gap:8px;padding:10px 0;border-bottom:1px solid rgba(255,255,255,.08);font-size:13px}
.badge{padding:4px 10px;border-radius:999px;font-size:11px;font-weight:800;white-space:nowrap}
.PASS{background:rgba(0,230,118,.18);color:#00e676}
.FAIL{background:rgba(255,82,82,.18);color:#ff5252}
.WAITB{background:rgba(255,193,7,.18);color:#ffc107}
.feedrow{display:flex;justify-content:space-between;gap:8px;padding:9px 0;border-bottom:1px solid rgba(255,255,255,.08);font-size:13px}
.nav{position:fixed;left:0;right:0;bottom:0;background:#0a0e1c;border-top:1px solid rgba(255,255,255,.14);display:flex;z-index:10}
.nav button{flex:1;background:none;color:#9aa7c7;border-radius:0;font-size:11px;padding:14px 2px}
.nav button.active{color:#ffd700}
.gauge-wrap{text-align:center;margin:6px 0 2px}
.gauge{width:260px;max-width:100%;margin:0 auto}
.gauge-labels{display:flex;justify-content:space-between;font-size:12px;font-weight:900}
.volbar{position:relative;height:18px;border-radius:999px;margin:30px 4px 10px;background:linear-gradient(90deg,#ff5252,#8a8f98 50%,#2196f3)}
.marker{position:absolute;top:-6px;width:3px;height:30px;background:#fff;transform:translateX(-50%)}
.marker span{position:absolute;top:-22px;left:50%;transform:translateX(-50%);font-size:10px;font-weight:800;white-space:nowrap}
.needle{position:absolute;top:-10px;width:5px;height:38px;background:#ffd700;border-radius:3px;transform:translateX(-50%)}
</style></head><body><div class="wrap">
<div class="brand"><b>TILISI <span class="gold">GOLD BI</span></b>
<span><span class="pill" id="clock">--</span>
<button onclick="logout()" style="background:rgba(255,255,255,.12);color:#fff;padding:8px 10px">Logout</button></span></div>
<div class="banner" id="feedBanner">FEED DOWN - CHECK MT5<br>
</div>

<section class="page active" id="page-signal">
<div class="card" id="priceCard"><div class="muted">XAUUSD - <span id="liveLabel">LIVE</span> - <span id="srcLabel"></span></div>
<div class="price" id="goldPrice">--</div><div class="muted" id="staleLine">Connecting...</div>
<div class="row" style="margin-top:12px">
<div><div class="muted">DXY</div><b id="dxyVal">-</b></div>
<div><div class="muted">RSI</div><b id="rsiVal">-</b></div>
<div><div class="muted">SESSION RANGE</div><b id="asiaVal">-</b></div>
</div></div>
<div class="card"><div class="muted">SIGNAL</div>
<div class="big"><span id="signalVal" class="wait">WAIT</span> - <span id="confVal">0%</span></div>
<div class="muted" id="engineNote">Waiting...</div><div class="small" id="invalidation">-</div>
<div class="gauge-wrap"><div class="gauge" id="gaugeBox"></div>
<div class="gauge-labels"><span class="sell">SELL</span><span class="wait">WAIT</span><span class="buy">BUY</span></div>
<div class="small" id="gaugeVal">Score 0</div></div>
<div class="row" style="margin-top:14px">
<button class="btn-buy" onclick="openMT5('BUY')">BUY - MT5</button>
<button class="btn-wait" onclick="openMT5('WAIT')">WAIT - MT5</button>
<button class="btn-sell" onclick="openMT5('SELL')">SELL - MT5</button>
</div></div>
<div class="card"><b>BUYER / SELLER PRESSURE</b><div id="pressure" style="margin:8px 0">Unavailable</div>
<div class="volbar" id="volBar"></div><div class="small">Estimate from gold futures volume. Not part of the signal.</div>
<div class="small" style="margin-top:12px">YESTERDAY'S RANGE</div><div class="volbar" id="rangeBar" style="background:#222a3a"></div>
<div class="row" style="justify-content:space-between"><b>PDL</b><span id="zone">-</span><b>PDH</b></div></div>
<div class="card"><b>BOS LEVELS</b><div class="row" style="margin-top:8px">
<div><div class="muted">BUY ABOVE</div><b class="buy" id="bosBuy">-</b></div>
<div><div class="muted">SELL BELOW</div><b class="sell" id="bosSell">-</b></div>
</div></div>
</section>

<section class="page" id="page-watchlist">
<div class="card"><b>WATCHLIST</b><div id="watchRows" style="margin-top:8px"></div>
<div class="small" style="margin-top:8px">US Oil is watchlist only, not a gate.</div></div>
</section>

<section class="page" id="page-gates">
<div class="card"><b>GATES</b><div id="gates">Loading...</div></div>
</section>

<section class="page" id="page-alerts">
<div class="card"><b>NOTIFICATIONS</b>
<div class="small" id="ntfyState" style="margin-top:6px">Checking...</div>
<button class="btn-gold" style="margin-top:12px" onclick="testPush()">Test Notification</button>
<button class="btn-ghost" style="margin-top:8px" onclick="setAlert()">Set Price Alert at Current Price</button>
</div>
</section>

<section class="page" id="page-health">
<div class="card"><b>FEED HEALTH</b><div id="feeds" style="margin-top:8px">-</div>
<button class="btn-gold" style="margin-top:12px" onclick="refresh()">Refresh now</button></div>
</section>
</div>

<nav class="nav">
<button class="active" onclick="showPage('signal',this)">Signal</button>
<button onclick="showPage('watchlist',this)">Watchlist</button>
<button onclick="showPage('gates',this)">Gates</button>
<button onclick="showPage('alerts',this)">Alerts</button>
<button onclick="showPage('health',this)">Health</button>
</nav>

<script>
const token=localStorage.getItem('tilisi_token'); if(!token) location.href='/';
let lastData={};
const GATE_ORDER=['G1_DXY','G2_TREND','G3_SESSION','G4_LIQ','G5_NEWS','G6_SR','G7_RSI','G8_YIELD','G9_SILVER','G10_SPX'];
const FEED_LABELS={'goldapi.io':'Gold Price - GoldAPI.io','gold-api':'Gold Price - Gold-API.com',
'goldprice.org':'Gold Price - GoldPrice.org','metals.live':'Gold Price - Metals.live',
'binance-PAXG':'Gold Price - Binance PAXG','DX-Y.NYB':'DXY Index - Yahoo Finance',
'%5ETNX':'US 10Y Yield - Yahoo Finance','SI%3DF':'Silver Futures - Yahoo Finance',
'%5EGSPC':'S&P 500 Index - Yahoo Finance','CL%3DF':'US Oil Futures - Yahoo Finance'};
function logout(){localStorage.removeItem('tilisi_token');location.href='/';}
function showPage(name,btn){
document.querySelectorAll('.page').forEach(p=>p.classList.remove('active'));
document.getElementById('page-'+name).classList.add('active');
document.querySelectorAll('.nav button').forEach(b=>b.classList.remove('active'));
btn.classList.add('active');window.scrollTo(0,0);}
function fmt(v){return (v===null||v===undefined)?'-':v}
function money(v){return (v===null||v===undefined)?'--':'$'+Number(v).toLocaleString('en-US',{minimumFractionDigits:2,maximumFractionDigits:2})}
function pct(v){return (v===null||v===undefined)?'':' ('+(v>=0?'+':'')+Number(v).toFixed(2)+'%)';}
function staleText(s){if(s===null||s===undefined)return 'No live price yet';
if(s<60)return 'Live - '+s+'s ago';return 'Last good '+Math.floor(s/60)+'m ago - NOT LIVE';}
function openMT5(action){
try{navigator.clipboard.writeText('TILISI '+action+' | XAUUSD '+document.getElementById('goldPrice').textContent);}catch(e){}
const isIOS=/iPad|iPhone|iPod/.test(navigator.userAgent);
window.location.href='mt5://';
setTimeout(()=>{window.location.href=isIOS?'https://apps.apple.com/app/metatrader-5/id413251709':
'https://play.google.com/store/apps/details?id=net.metaquotes.metatrader5';},1500);}
async function testPush(){const r=await fetch('/api/test-push',{method:'POST',headers:{Authorization:'Bearer '+token}});
const d=await r.json();alert(d.message||'Sent');}
async function setAlert(){const p=lastData.gold;if(!p||['FEED_DOWN','CLOSED','STALE'].includes(lastData.engine_status)){alert('No live price yet');return;}
const r=await fetch('/api/alerts',{method:'POST',headers:{Authorization:'Bearer '+token,'Content-Type':'application/json'},
body:JSON.stringify({price:p})});const d=await r.json();alert(d.ok?'Alert set at $'+p:'Failed');}
function drawGauge(score){
const s=Math.max(-100,Math.min(100,score||0));
document.getElementById('gaugeBox').innerHTML=
'<svg viewBox="0 0 260 150" style="width:100%;overflow:visible">'+
'<path d="M 20 130 A 110 110 0 0 1 240 130" fill="none" stroke="#222a3a" stroke-width="18" stroke-linecap="round"/>'+
'<path d="M 20 130 A 110 110 0 0 1 95 30" fill="none" stroke="#ff5252" stroke-width="18" stroke-linecap="round"/>'+
'<path d="M 95 30 A 110 110 0 0 1 165 30" fill="none" stroke="#ffc107" stroke-width="18"/>'+
'<path d="M 165 30 A 110 110 0 0 1 240 130" fill="none" stroke="#00e676" stroke-width="18" stroke-linecap="round"/>'+
'<g style="transform-origin:130px 130px;transform:rotate('+(s*0.9)+'deg);transition:transform .6s ease">'+
'<line x1="130" y1="130" x2="130" y2="42" stroke="#fff" stroke-width="4" stroke-linecap="round"/>'+
'<circle cx="130" cy="130" r="10" fill="#ffd700"/><circle cx="130" cy="130" r="4" fill="#05070f"/></g></svg>';
document.getElementById('gaugeVal').textContent='Score '+s+(s<=-20?' - SELL BIAS':s>=20?' - BUY BIAS':' - WAIT');}
function drawVol(d){
const f=d.flow||{},has=v=>v!==null&&v!==undefined,mark=v=>'<div class="needle" style="left:'+Math.max(2,Math.min(98,v))+'%"></div>';
document.getElementById('pressure').textContent=has(f.buy_pct)?'Buyers '+f.buy_pct+'% / Sellers '+(100-f.buy_pct)+'%':'Unavailable';
document.getElementById('volBar').innerHTML=has(f.buy_pct)?mark(f.buy_pct):'';
document.getElementById('rangeBar').innerHTML=has(f.position)?mark(f.position):'';
document.getElementById('zone').textContent=has(f.position)?f.zone+' ('+f.position+'%)':'Unavailable';}
async function refresh(){try{
const res=await fetch('/api/dashboard',{headers:{Authorization:'Bearer '+token}});
if(res.status===401){logout();return;}
const d=await res.json();const ban=document.getElementById('feedBanner');
if(res.status===402){ban.textContent='Trial ended. Pay to Till '+d.till+', then refresh.';ban.classList.add('show');return;}
lastData=d;const isDown=['FEED_DOWN','CLOSED','STALE'].includes(d.engine_status);
if(isDown)ban.textContent=d.engine_status.replace('_',' ')+' - '+d.engine_note;
document.getElementById('feedBanner').classList.toggle('show',isDown);
document.getElementById('priceCard').classList.toggle('feeddown',isDown);
document.getElementById('liveLabel').textContent=isDown?d.engine_status.replace('_',' '):'LIVE';
document.getElementById('liveLabel').style.color=isDown?'#ff5252':'#00e676';
document.getElementById('srcLabel').textContent=d.gold_source?('via '+d.gold_source):'';
document.getElementById('goldPrice').textContent=money(d.gold);
document.getElementById('staleLine').textContent=d.engine_status==='CLOSED'?'Market closed - last quoted price':isDown?staleText(d.gold_stale_seconds):'Live price from feed';
document.getElementById('dxyVal').textContent=fmt(d.dxy)+pct(d.dxy_change);
document.getElementById('rsiVal').textContent=fmt(d.rsi);
const wl=d.watchlist||{};
const rows=[['US 10Y Yield',wl.us10y,wl.us10y_change],['Silver',wl.silver,wl.silver_change],
['S&P 500',wl.spx,wl.spx_change],['US Oil',wl.oil,wl.oil_change]];
document.getElementById('watchRows').innerHTML=rows.map(r=>
'<div class="feedrow"><span>'+r[0]+'</span><b>'+fmt(r[1])+pct(r[2])+'</b></div>').join('');
const bl=d.bos_levels||{};
document.getElementById('asiaVal').textContent=(bl.high&&bl.low)?bl.low.toFixed(1)+' - '+bl.high.toFixed(1):'Forming...';
const sig=isDown?'WAIT':(d.signal||'WAIT');const el=document.getElementById('signalVal');
el.textContent=sig;el.className=sig.includes('BUY')?'buy':sig.includes('SELL')?'sell':'wait';
document.getElementById('confVal').textContent=(isDown?0:(d.confidence||0))+'%';
document.getElementById('engineNote').textContent=d.engine_note||d.ai_analyst||'';
document.getElementById('invalidation').textContent=d.invalidation||'';
document.getElementById('bosBuy').textContent=bl.buy_trigger?money(bl.buy_trigger):'-';
document.getElementById('bosSell').textContent=bl.sell_trigger?money(bl.sell_trigger):'-';
document.getElementById('clock').textContent=d.timestamp||'';
drawGauge(isDown?0:(d.gauge_score||0));
drawVol(d);
document.getElementById('ntfyState').textContent=d.ntfy_configured?
[d.telegram?'Telegram connected':'',d.alert_topic?'ntfy price alerts: subscribe to '+d.alert_topic:''].filter(Boolean).join(' | '):'Alerts not set up in Render';
const fs=d.feed_status||{};
document.getElementById('feeds').innerHTML=
'<div class="feedrow"><span>Engine Status</span><b>'+fmt(d.engine_status)+'</b></div>'+
'<div class="feedrow"><span>Gold Source In Use</span><b>'+fmt(d.gold_source)+'</b></div>'+
'<div class="feedrow"><span>Gold Price Age</span><b>'+(d.engine_status==='CLOSED'?'Market closed':isDown?staleText(d.gold_stale_seconds):'Live')+'</b></div>'+
'<div class="feedrow"><span>Notifications</span><b>'+(d.ntfy_configured?'Configured':'Not set')+'</b></div>'+
Object.entries(fs).map(([k,v])=>'<div class="feedrow"><span>'+(FEED_LABELS[k]||k)+'</span><b>'+v+'</b></div>').join('');
const g=d.gates||{};
const badge=st=>'<span class="badge '+(st==='PASS'?'PASS':st==='FAIL'?'FAIL':'WAITB')+'">'+st+'</span>';
document.getElementById('gates').innerHTML=GATE_ORDER.filter(k=>g[k]).length?
GATE_ORDER.filter(k=>g[k]).map(k=>{const gg=g[k];
return '<div class="gate"><span><b>'+k+'</b><br><span class="small">'+(gg.note||'')+'</span></span>'+
'<span>BUY '+badge(gg.buy_status)+' SELL '+badge(gg.sell_status)+'</span></div>';}).join('')
:'Gates unavailable.';
}catch(e){document.getElementById('engineNote').textContent='Cannot reach server.';}}
refresh();setInterval(refresh,5000);
</script></body></html>"""

# ---------------------------------------------------------------- routes
@app.route('/')
def index(): return Response(LOGIN_HTML, mimetype='text/html')
@app.route('/dashboard')
def dashboard_page(): return Response(DASH_HTML, mimetype='text/html')
@app.route('/health')
def health():
    return jsonify({"status":"ok","version":"16.0","time":datetime.now(timezone.utc).isoformat(),
                    "last_gold":last_gold,"feed_status":feed_status,
                    "ntfy_configured":push_ready(),"telegram":USE_TG,"data_dir":DATA_DIR})
@app.route('/api/health/feeds')
@require_auth
def health_feeds():
    get_gold_price(); get_dxy()
    return jsonify({"last_gold":last_gold,"last_dxy":last_dxy,"watchlist":get_watchlist(),
                    "feed_status":feed_status,"ntfy_configured":push_ready(),"telegram":USE_TG})
@app.route('/api/status')
@require_auth
@require_subscription
def api_status(): return jsonify(get_signal())
@app.route('/api/test-push', methods=['POST'])
@require_auth
def test_push():
    ok=send_push("TILISI TEST","Notifications are working.")
    return jsonify({"ok":ok,"message":push_error["msg"]})
@app.route('/api/auth/register', methods=['POST'])
def register():
    data=request.get_json() or {}; phone=normalize_phone(data.get('phone',''))
    password=data.get('password'); email=data.get('email','')
    if not phone or not password: return jsonify({"error":"phone and password required"}),400
    if len(password)<6: return jsonify({"error":"Password needs 6+ characters"}),400
    if limited("reg:"+phone): return jsonify({"error":"Too many attempts, try later"}),429
    conn=get_db()
    try:
        paid=conn.execute("SELECT id FROM users WHERE phone=? AND password='!'",(phone,)).fetchone()
        if paid:  # account created by a payment, set its password
            conn.execute("UPDATE users SET password=? WHERE id=?",(generate_password_hash(password),paid['id'])); conn.commit()
            return jsonify({"token":create_token(paid['id']),"phone":phone})
        conn.execute("INSERT INTO users (phone,email,password,created_at,login_count) VALUES (?,?,?,?,?)",
                     (phone,email,generate_password_hash(password),datetime.now().isoformat(),1)); conn.commit()
        user=conn.execute("SELECT id FROM users WHERE phone=?",(phone,)).fetchone()
        return jsonify({"message":"Registered","phone":phone,"token":create_token(user['id']),
                        "need_payment":False,"login_count":1,"free_mode":FREE_TRIAL_MODE,"free_logins":FREE_LOGINS})
    except sqlite3.IntegrityError: return jsonify({"error":"Phone exists, login"}),400
    finally: conn.close()
@app.route('/api/auth/login', methods=['POST'])
def login():
    data=request.get_json() or {}; raw=normalize_phone(data.get('phone','')); conn=get_db()
    if limited("login:"+raw): conn.close(); return jsonify({"error":"Too many attempts, try later"}),429
    user=conn.execute("SELECT * FROM users WHERE phone=?",(raw,)).fetchone()
    if not user or not user['password']=='!' or not check_password_hash(user['password'], data.get('password','')):
        conn.close(); return jsonify({"error":"Invalid phone or password"}),401
    new_count=(user['login_count'] or 0)+1
    conn.execute("UPDATE users SET login_count=? WHERE id=?",(new_count,user['id'])); conn.commit()
    user=conn.execute("SELECT * FROM users WHERE phone=?",(raw,)).fetchone(); conn.close()
    return jsonify({"token":create_token(user['id']),"phone":user['phone'],"subscription_active":has_access(user),
                    "subscription_until":user['subscription_until'],"login_count":new_count,"free_mode":FREE_TRIAL_MODE})
@app.route('/api/pay/stk', methods=['POST'])
@require_auth
def stk_push():
    data=request.get_json() or {}; phone=normalize_phone(data.get('phone',''))
    try: amount=int(data.get('amount',799))
    except Exception: return jsonify({"error":"Invalid amount"}),400
    if FREE_TRIAL_MODE: return jsonify({"success":False,"free_mode":True,"message":"FREE MODE - No STK needed."})
    try:
        access_token=get_access_token(); timestamp=datetime.now().strftime("%Y%m%d%H%M%S")
        password=base64.b64encode(f"{SHORTCODE}{PASSKEY}{timestamp}".encode()).decode()
        payload={"BusinessShortCode":SHORTCODE,"Password":password,"Timestamp":timestamp,
                 "TransactionType":"CustomerBuyGoodsOnline","Amount":amount,"PartyA":phone,
                 "PartyB":TILL_NUMBER,"PhoneNumber":phone,"CallBackURL":CALLBACK_URL,
                 "AccountReference":f"TILISI{amount}","TransactionDesc":f"Tilisi {amount}"}
        r=requests.post(f"{BASE_URL}/mpesa/stkpush/v1/processrequest",json=payload,
                        headers={"Authorization":f"Bearer {access_token}",**UA},timeout=20)
        return jsonify({"daraja":r.json(),"status":r.status_code,"phone":phone,"amount":amount})
    except Exception as e: return jsonify({"error":str(e)}),500
@app.route('/api/alerts', methods=['GET','POST'])
@require_auth
def alerts():
    if request.method=='POST':
        d=request.get_json() or {}
        try: price=float(d.get('price',0))
        except Exception: return jsonify({"error":"Invalid price"}),400
        price_alerts.append({"user_id":request.user_id,"price":price,"created":datetime.now().isoformat()})
        save_json(PRICE_ALERTS_FILE,price_alerts)
        return jsonify({"ok":True,"alerts":[a for a in price_alerts if a["user_id"]==request.user_id][-5:]})
    return jsonify({"alerts":[a for a in price_alerts if a['user_id']==request.user_id]})
@app.route('/api/c2b/register', methods=['GET','POST'])
def c2b_register():
    if not ADMIN_KEY or not C2B_SECRET or not hmac.compare_digest(request.args.get('key','').encode(),ADMIN_KEY.encode()): return jsonify({"error":"Forbidden"}),403
    try:
        token=get_access_token()
        payload={"ShortCode":STORE_NUMBER,"ResponseType":"Completed",
                 "ConfirmationURL":C2B_CONFIRMATION_URL,"ValidationURL":C2B_VALIDATION_URL}
        r=requests.post(f"{BASE_URL}/mpesa/c2b/v1/registerurl",json=payload,
                        headers={"Authorization":f"Bearer {token}",**UA},timeout=20)
        return jsonify({"daraja":r.json(),"status":r.status_code})
    except Exception as e: return jsonify({"error":str(e)}),500
@app.route('/api/c2b/validation', methods=['POST'])
def c2b_validation(): return jsonify({"ResultCode":0,"ResultDesc":"Accepted"})
@app.route('/api/c2b/confirmation', methods=['POST'])
def c2b_confirmation():
    if not C2B_SECRET or not hmac.compare_digest(request.args.get('k','').encode(),C2B_SECRET.encode()): return jsonify({"ResultCode":1,"ResultDesc":"Rejected"}),403
    data=request.get_json() or {}
    try:
        trans_id=data.get('TransID'); trans_amount=data.get('TransAmount'); phone=data.get('MSISDN')
        if not trans_id or not phone: return jsonify({"ResultCode":0,"ResultDesc":"Accepted"})
        amount=int(float(trans_amount or 0)); conn=get_db()
        if conn.execute("SELECT * FROM payments WHERE mpesa_receipt=?",(trans_id,)).fetchone():
            conn.close(); return jsonify({"ResultCode":0,"ResultDesc":"Already processed"})
        user=conn.execute("SELECT * FROM users WHERE phone=?",(phone,)).fetchone()
        if not user:
            conn.execute("INSERT INTO users (phone,password,created_at,login_count) VALUES (?,?,?,?)",
                         (phone,'!',datetime.now().isoformat(),0)); conn.commit()
            user=conn.execute("SELECT * FROM users WHERE phone=?",(phone,)).fetchone()
        days=30 if amount>=1500 else 7 if amount>=100 else 1
        until=datetime.now()+timedelta(days=days)
        conn.execute("INSERT INTO payments (user_id,phone,amount,mpesa_receipt,status,created_at) VALUES (?,?,?,?,?,?)",
                     (user['id'],phone,amount,trans_id,'COMPLETED',datetime.now().isoformat()))
        conn.execute("UPDATE users SET subscription_until=?, is_active=1 WHERE id=?",
                     (until.isoformat(),user['id'])); conn.commit(); conn.close()
        subs_db[phone]=until.isoformat(); save_json(SUBS_FILE,subs_db)
        broadcast_notification(phone,amount,trans_id,days)
    except Exception as e: print(f"C2B CONF ERROR {e}")
    return jsonify({"ResultCode":0,"ResultDesc":"Accepted"})
@app.route('/api/notifications/latest', methods=['GET'])
def latest_notification():
    phone=request.args.get('phone','')
    if not phone: return jsonify({"active":FREE_TRIAL_MODE,"free_mode":FREE_TRIAL_MODE,"free_logins":FREE_LOGINS})
    phone=normalize_phone(phone); conn=get_db()
    user=conn.execute("SELECT * FROM users WHERE phone=?",(phone,)).fetchone(); conn.close()
    if FREE_TRIAL_MODE:
        return jsonify({"active":True,"free_mode":True,
                        "login_count":user['login_count'] if user else 0,"free_logins":FREE_LOGINS})
    if not user:
        return jsonify({"active":False,"until":None,"phone":phone,"latest_notification":None,
                        "login_count":0,"free_logins":FREE_LOGINS})
    active=False
    if user['subscription_until']:
        try: active=datetime.fromisoformat(user['subscription_until'])>datetime.now()
        except Exception: pass
    return jsonify({"active":active,"until":user['subscription_until'],"phone":phone,
                    "latest_notification":next((n for n in reversed(notif_db) if n.get("phone")==phone),None),
                    "login_count":user['login_count'],"free_logins":FREE_LOGINS})
@app.route('/api/my-subscription', methods=['GET'])
@require_auth
def my_sub():
    conn=get_db(); user=conn.execute("SELECT * FROM users WHERE id=?",(request.user_id,)).fetchone(); conn.close()
    if not user: return jsonify({"active":False}),404
    lc=user['login_count'] or 0
    if FREE_TRIAL_MODE: return jsonify({"active":True,"free_mode":True,"login_count":lc,"free_logins":FREE_LOGINS})
    active=has_access(user)
    return jsonify({"active":active,"until":user['subscription_until'],"phone":user['phone'],
                    "login_count":lc,"free_logins":FREE_LOGINS})
@app.route('/api/dashboard', methods=['GET'])
@require_auth
@require_subscription
def dashboard(): return jsonify({**get_signal(),"alert_topic":user_topic(request.user_id)})
@app.route('/api/callback', methods=['POST'])
def callback():
    print(f"STK CALLBACK: {request.get_data()}")
    return jsonify({"ResultCode":0,"ResultDesc":"Accepted"})
@app.route('/api/fcm/register', methods=['POST'])
def api_fcm_reg():
    token=(request.json or {}).get('token')
    if token and token not in fcm_tokens: fcm_tokens.append(token); save_json(FCM_FILE,fcm_tokens)
    return jsonify({"ok":True})
@app.route('/api/ping')
def ping(): return jsonify({"pong":True,"time":datetime.now(timezone.utc).isoformat()})
if __name__ == '__main__':
        app.run(host='0.0.0.0', port=int(os.environ.get("PORT", 10000)))
        
