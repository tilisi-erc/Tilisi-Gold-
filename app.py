# TILISI GOLD BI v15.7 - RENDER-PROOF - TILISI COLORS KEPT
# FIXES: 1) Render sleep wipes memory -> state saved to JSON file every tick
# 2) Render shared IP blocked -> User-Agent + 5 sources + retry
# 3) Multi-worker breaks in-memory -> FORCE 1 worker (see Procfile note at bottom)
# 4) Login = door, dashboard = inside  5) ntfy real alerts  6) BUY/WAIT/SELL -> MT5 or Store
# v15.7: 24h BOS all sessions + Speedometer gauge + Explanations removed + goldapi.io primary
# Colors: bg #05070f, gold #ffd700, glass cards, BUY #00e676, SELL #ff5252, WAIT #ffc107
import os, base64, requests, json, time, sqlite3, secrets, jwt, threading, atexit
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
print("=== TILISI v15.7 RENDER-PROOF LOADED ===")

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
NTFY_TOPIC = os.getenv("NTFY_TOPIC", "")

DATA_DIR = os.getenv("DATA_DIR", ".")
def _p(name): return os.path.join(DATA_DIR, name)
ALERTS_FILE = _p("tilisi_alerts.json"); FCM_FILE = _p("tilisi_fcm.json"); SUBS_FILE = _p("subs.json")
NOTIF_FILE = _p("notifications.json"); PRICE_ALERTS_FILE = _p("price_alerts.json")
LEVELS_FILE = _p("tilisi_levels.json"); STATE_FILE = _p("tilisi_state.json")
DB_FILE = _p("tilisi.db")

UA = {"User-Agent": "Mozilla/5.0 (Tilisi-Gold-BI/15.7)"}

def _load_json(path, default):
    try:
        if os.path.exists(path):
            with open(path) as f: return json.load(f)
    except Exception: pass
    return default

alerts_db = _load_json(ALERTS_FILE, []); fcm_tokens = _load_json(FCM_FILE, [])
subs_db = _load_json(SUBS_FILE, []); notif_db = _load_json(NOTIF_FILE, [])
price_alerts = _load_json(PRICE_ALERTS_FILE, []); levels_store = _load_json(LEVELS_FILE, {})
_state = _load_json(STATE_FILE, {})

price_history = deque(_state.get("price_history", []), maxlen=500)
asia_data = _state.get("asia_data") or {"date": "", "high": None, "low": None}
# 24h sessions - each session keeps its own range
sessions_data = _state.get("sessions_data") or {
    "sydney": {"date": "", "high": None, "low": None},
    "asia": {"date": "", "high": None, "low": None},
    "london": {"date": "", "high": None, "low": None},
    "ny": {"date": "", "high": None, "low": None},
}
prev_day = levels_store.get("prev_day") or {"date": "", "high": None, "low": None}
curr_day = levels_store.get("curr_day") or {"date": "", "high": None, "low": None}
last_gold = _state.get("last_gold") or {"price": None, "at": 0, "source": None}
last_dxy = _state.get("last_dxy") or {"value": None, "at": 0}
feed_status = {}
_last_bos_key = {"key": None}
_state_lock = threading.Lock()

def save_json(path, data):
    try:
        with open(path, 'w') as f: json.dump(data, f)
    except Exception: pass
def save_levels(): save_json(LEVELS_FILE, {"prev_day": prev_day, "curr_day": curr_day})
def save_state():
    with _state_lock:
        save_json(STATE_FILE, {"price_history": list(price_history), "asia_data": asia_data,
            "sessions_data": sessions_data, "last_gold": last_gold, "last_dxy": last_dxy})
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

# ============ NTFY ============
def send_push(title, msg):
    if not NTFY_TOPIC: return False
    try:
        requests.post(f"https://ntfy.sh/{NTFY_TOPIC}", data=msg.encode("utf-8"),
            headers={"Title": title, "Priority": "high", "Tags": "gold", "User-Agent": UA["User-Agent"]}, timeout=8)
        return True
    except Exception as e: print(f"NTFY FAIL {e}"); return False

# ============ GOLD - goldapi.io PRIMARY, others fallback, NEVER invent price ============
def _try(name, fn):
    for attempt in range(2):
        try:
            p = fn()
            if p and 1000 < p < 10000: feed_status[name] = f"OK {p:.2f}"; return p
            feed_status[name] = f"BAD {p}"; return None
        except Exception as e:
            feed_status[name] = f"FAIL {str(e)[:80]}"
            time.sleep(0.5)
    return None
def _save_gold(p, src):
    last_gold["price"] = p; last_gold["at"] = time.time(); last_gold["source"] = src; return p
def get_gold_price():
    # 1) goldapi.io FIRST if key exists - as requested
    if GOLDAPI_KEY:
        p = _try("goldapi.io", lambda: float(requests.get('https://www.goldapi.io/api/XAU/USD', timeout=6, headers={"x-access-token": GOLDAPI_KEY, **UA}).json().get("price") or 0))
        if p: return _save_gold(p, "goldapi.io")
    # 2) Fallbacks only if goldapi.io fails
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
    p = _try("binance-PAXG", lambda: float(requests.get('https://api.binance.com/api/v3/ticker/price?symbol=PAXGUSDT', timeout=6, headers=UA).json().get("price") or 0))
    if p: return _save_gold(p, "binance-PAXG*")
    return None
def get_dxy():
    try:
        r = requests.get('https://api.exchangerate-api.com/v4/latest/USD', timeout=6, headers=UA).json(); rates = r.get('rates') or {}
        eur_usd = 1.0/float(rates["EUR"]); usd_jpy = float(rates["JPY"]); gbp_usd = 1.0/float(rates["GBP"])
        usd_cad = float(rates["CAD"]); usd_sek = float(rates["SEK"]); usd_chf = float(rates["CHF"])
        dxy = 50.14348112 * (eur_usd**-0.576)*(usd_jpy**0.136)*(gbp_usd**-0.119)*(usd_cad**0.091)*(usd_sek**0.042)*(usd_chf**0.036)
        if 80 < dxy < 130: last_dxy["value"]=dxy; last_dxy["at"]=time.time(); return dxy
    except Exception: pass
    return None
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
    today=datetime.now(timezone.utc).strftime("%Y-%m-%d")
    if curr_day.get("date")!=today:
        if curr_day.get("date") and curr_day.get("high") is not None: prev_day={"date":curr_day["date"],"high":curr_day["high"],"low":curr_day["low"]}
        curr_day={"date":today,"high":price,"low":price}; save_levels()
    else:
        if curr_day.get("high") is None: curr_day={"date":today,"high":price,"low":price}
        else: curr_day["high"]=max(curr_day["high"],price); curr_day["low"]=min(curr_day["low"],price)
        save_levels()
    return prev_day

# --- 24h SESSIONS (EAT) ---
def session_for_eat_hour(h):
    if 1 <= h < 10: return "sydney"
    if 3 <= h < 12: return "asia"
    if 10 <= h < 19: return "london"
    if 15 <= h < 24 or h == 0: return "ny"
    return "asia"
def session_label(name, h):
    return {"sydney": f"Sydney {h}:00", "asia": f"Asia {h}:00", "london": f"London {h}:00", "ny": f"NY {h}:00"}.get(name, f"{name} {h}:00")
def update_session_ranges(price, eat_hour):
    global asia_data, sessions_data
    today=datetime.now(timezone.utc).strftime("%Y-%m-%d")
    # Update every session that is active at this hour (overlaps allowed)
    active = []
    if 1 <= eat_hour <= 9: active.append("sydney")
    if 3 <= eat_hour <= 11: active.append("asia")
    if 10 <= eat_hour <= 18: active.append("london")
    if eat_hour >= 15 or eat_hour == 0: active.append("ny")
    if not active: active = ["asia"]
    for s in active:
        d = sessions_data.get(s) or {"date": "", "high": None, "low": None}
        if d["date"] != today: d = {"date": today, "high": price, "low": price}
        elif d["high"] is None: d = {"date": today, "high": price, "low": price}
        else: d["high"] = max(d["high"], price); d["low"] = min(d["low"], price)
        sessions_data[s] = d
        if s == "asia": asia_data = d
    save_state()
    return sessions_data
def get_prev_session_range(eat_hour):
    # Use the most recently completed session with a range
    order = ["sydney", "asia", "london", "ny"]
    cur = session_for_eat_hour(eat_hour)
    # Try previous sessions in reverse order, then current if it has range
    idx = order.index(cur) if cur in order else 1
    for i in range(4):
        s = order[(idx - 1 - i) % 4]
        d = sessions_data.get(s) or {}
        if d.get("high") is not None and d.get("low") is not None:
            return s, d["high"], d["low"]
    # Fallback to current
    d = sessions_data.get(cur) or {}
    return cur, d.get("high"), d.get("low")
def update_asia_range(price):
    eat_hour=(datetime.now(timezone.utc).hour+3)%24; today=datetime.now(timezone.utc).strftime("%Y-%m-%d")
    global asia_data
    if asia_data["date"]!=today: asia_data={"date":today,"high":None,"low":None}
    if 1<=eat_hour<=9:
        if asia_data["high"] is None: asia_data["high"]=price; asia_data["low"]=price
        else: asia_data["high"]=max(asia_data["high"],price); asia_data["low"]=min(asia_data["low"],price)
    save_state()
    return asia_data["high"], asia_data["low"]

def _feed_down_response(reason):
    return {"engine_status":"FEED_DOWN","engine_note":reason,"signal":"WAIT","confidence":0,"bos_up":False,"gauge_score":0,
        "gold":last_gold["price"],"gold_source":last_gold["source"],"gold_stale_seconds":int(time.time()-last_gold["at"]) if last_gold["at"] else None,
        "dxy":last_dxy["value"],"rsi":None,"regime":"FEED_DOWN","gates":{},"score_buy":0,"score_sell":0,"notify_stage":"FEED_DOWN",
        "timestamp":f"{datetime.now(timezone.utc).strftime('%H:%M:%S')} / {(datetime.now(timezone.utc).hour+3)%24}:00 EAT",
        "ai_analyst":"FEED DOWN - Do not trade off this screen. Check MT5.","invalidation":"Feed down",
        "bos_levels":{"high":None,"low":None,"buy_trigger":None,"sell_trigger":None},"feed_status":feed_status,"ntfy_configured":bool(NTFY_TOPIC),"render_note":"If all feeds FAIL on Render but work on phone, Render IP is blocked - add GOLDAPI_KEY or move host."}
def v9_bos_engine(gold_price=None, dxy_val=None):
    if gold_price is None: gold_price=get_gold_price()
    if gold_price is None: return _feed_down_response("All gold feeds failed. Showing last good price only.")
    if dxy_val is None: dxy_val=get_dxy()
    price_history.append(float(gold_price)); prices=list(price_history); save_state()
    eat_hour=(datetime.now(timezone.utc).hour+3)%24
    update_session_ranges(gold_price, eat_hour)
    sess_name, range_high, range_low = get_prev_session_range(eat_hour)
    pd=update_day_levels(gold_price); pdh=pd.get("high"); pdl=pd.get("low")
    if range_high is None or range_low is None:
        return {"engine_status":"SCANNING","engine_note":"Session range forming","bos_levels":{"high":None,"low":None,"buy_trigger":None,"sell_trigger":None},
            "signal":"WAIT","confidence":0,"bos_up":False,"gauge_score":0,"gold":round(gold_price,2),"gold_source":last_gold["source"],"dxy":round(dxy_val,2) if dxy_val else None,"rsi":None,"regime":"SCANNING","gates":{},"score_buy":0,"score_sell":0,"notify_stage":"SCANNING","timestamp":f"{datetime.now(timezone.utc).strftime('%H:%M:%S')} / {eat_hour}:00 EAT","ai_analyst":"Waiting for session range","invalidation":"No BOS yet","feed_status":feed_status,"ntfy_configured":bool(NTFY_TOPIC),"session":sess_name}
    BOS_BUFFER=5.0; bos_buy_level=range_high+BOS_BUFFER; bos_sell_level=range_low-BOS_BUFFER
    gates={}
    if dxy_val is None: g1_buy,g1_sell,g1_note="WAIT","WAIT","DXY feed down"
    elif dxy_val<99.8: g1_buy,g1_sell,g1_note="PASS","FAIL",f"DXY {dxy_val:.2f}"
    elif dxy_val>100.8: g1_buy,g1_sell,g1_note="FAIL","PASS",f"DXY {dxy_val:.2f}"
    else: g1_buy,g1_sell,g1_note="WAIT","WAIT",f"DXY {dxy_val:.2f}"
    gates['G1_DXY']={"buy_status":g1_buy,"sell_status":g1_sell,"weight":0.30,"note":g1_note}
    ema50=ema(prices,50); ema200=ema(prices,200)
    if ema50 is None or ema200 is None: g2_buy,g2_sell,tn="WAIT","WAIT",f"Collecting history ({len(prices)}/200)"
    elif gold_price>ema50>ema200: g2_buy,g2_sell,tn="PASS","FAIL",f"UP EMA50 {ema50:.0f} > EMA200 {ema200:.0f}"
    elif gold_price<ema50<ema200: g2_buy,g2_sell,tn="FAIL","PASS",f"DOWN EMA50 {ema50:.0f} < EMA200 {ema200:.0f}"
    else: g2_buy,g2_sell,tn="WAIT","WAIT",f"RANGING EMA50 {ema50:.0f} EMA200 {ema200:.0f}"
    gates['G2_TREND']={"buy_status":g2_buy,"sell_status":g2_sell,"weight":0.25,"note":tn}
    # G3 - 24h: all sessions PASS now
    sess = session_label(session_for_eat_hour(eat_hour), eat_hour)
    gates['G3_SESSION']={"buy_status":"PASS","sell_status":"PASS","weight":0.10,"note":sess}
    if pdl is None or pdh is None: g4b,g4s,liq="WAIT","WAIT","No prev day yet"
    elif gold_price<pdl+8: g4b,g4s,liq="PASS","WAIT",f"Near PDL {pdl:.0f}"
    elif gold_price>pdh-8: g4b,g4s,liq="WAIT","PASS",f"Near PDH {pdh:.0f}"
    else: g4b,g4s,liq="WAIT","WAIT",f"Mid PDH {pdh:.0f} PDL {pdl:.0f}"
    gates['G4_LIQ']={"buy_status":g4b,"sell_status":g4s,"weight":0.10,"note":liq}
    is_news=eat_hour in [15,16]; g5="FAIL" if is_news else "PASS"
    gates['G5_NEWS']={"buy_status":g5,"sell_status":g5,"weight":0.15,"blocking":True,"note":"RED NEWS 15-16 EAT" if is_news else "No news block"}
    if pdh is not None and abs(gold_price-pdh)<5: g6b,g6s,sr="FAIL","PASS",f"Res PDH {pdh:.0f}"
    elif pdl is not None and abs(gold_price-pdl)<5: g6b,g6s,sr="PASS","FAIL",f"Sup PDL {pdl:.0f}"
    else: g6b,g6s,sr="WAIT","WAIT","Mid"
    gates['G6_SR']={"buy_status":g6b,"sell_status":g6s,"weight":0.05,"note":sr}
    rsi=rsi_from_prices(prices,14)
    if rsi is None: g7b,g7s,rsi_note="WAIT","WAIT",f"Collecting RSI ({len(prices)}/15)"
    elif 30<=rsi<=55: g7b,g7s,rsi_note="PASS","WAIT",f"RSI {rsi:.0f}"
    elif rsi>75: g7b,g7s,rsi_note="FAIL","WAIT",f"RSI {rsi:.0f} overbought"
    elif rsi<30: g7b,g7s,rsi_note="WAIT","PASS",f"RSI {rsi:.0f} oversold"
    else: g7b,g7s,rsi_note="WAIT","WAIT",f"RSI {rsi:.0f}"
    gates['G7_RSI']={"buy_status":g7b,"sell_status":g7s,"weight":0.05,"note":rsi_note}
    score_buy=sum(g['weight'] for g in gates.values() if g['buy_status']=="PASS"); score_sell=sum(g['weight'] for g in gates.values() if g['sell_status']=="PASS")
    # Speedometer: -100 SELL to +100 BUY
    gauge_score = int(round((score_buy - score_sell) * 100))
    bos_type=None
    if gold_price>bos_buy_level: bos_type="BUY"
    elif gold_price<bos_sell_level: bos_type="SELL"
    if not bos_type:
        return {"engine_status":"SCANNING","engine_note":f"{sess_name.upper()} {range_low:.1f}-{range_high:.1f} Waiting BOS","bos_levels":{"high":round(range_high,2),"low":round(range_low,2),"buy_trigger":round(bos_buy_level,2),"sell_trigger":round(bos_sell_level,2)},"signal":"WAIT","confidence":int(max(score_buy,score_sell)*100),"bos_up":False,"gauge_score":gauge_score,"gold":round(gold_price,2),"gold_source":last_gold["source"],"dxy":round(dxy_val,2) if dxy_val else None,"rsi":round(rsi,1) if rsi else None,"regime":"SCANNING","gates":gates,"score_buy":round(score_buy,2),"score_sell":round(score_sell,2),"notify_stage":"SCANNING","timestamp":f"{datetime.now(timezone.utc).strftime('%H:%M:%S')} / {eat_hour}:00 EAT","ai_analyst":f"IDLE ${range_low:.0f}-${range_high:.0f} Bull {int(score_buy*100)}% Bear {int(score_sell*100)}%","invalidation":f"BUY <{bos_sell_level:.0f} | SELL >{bos_buy_level:.0f}","feed_status":feed_status,"ntfy_configured":bool(NTFY_TOPIC),"session":sess_name}
    if is_news: signal,conf,stage="WAIT",0,"BLOCKED_NEWS"
    elif bos_type=="BUY":
        if score_buy>=0.70: signal,conf,stage="BUY",int(score_buy*100),"CONFIRMED"
        elif score_buy>=0.40: signal,conf,stage="WAIT",int(score_buy*100),"WEAK_BOS"
        else: signal,conf,stage="WAIT",int(score_buy*100),"BOS_UP"
    else:
        if score_sell>=0.70: signal,conf,stage="SELL",int(score_sell*100),"CONFIRMED"
        elif score_sell>=0.40: signal,conf,stage="WAIT",int(score_sell*100),"WEAK_BOS"
        else: signal,conf,stage="WAIT",int(score_sell*100),"BOS_UP"
    return {"engine_status":f"BOS {bos_type} ACTIVE","engine_note":f"BOS {bos_type} {gold_price:.1f}","bos_levels":{"high":round(range_high,2),"low":round(range_low,2),"buy_trigger":round(bos_buy_level,2),"sell_trigger":round(bos_sell_level,2)},"bos_type":bos_type,"bos_up":True,"signal":signal,"confidence":conf,"gauge_score":gauge_score,"gold":round(gold_price,2),"gold_source":last_gold["source"],"dxy":round(dxy_val,2) if dxy_val else None,"rsi":round(rsi,1) if rsi else None,"regime":"TRENDING" if g2_buy=="PASS" or gates['G2_TREND']['sell_status']=="PASS" else "RANGING","notify_stage":stage,"score_buy":round(score_buy,2),"score_sell":round(score_sell,2),"gates":gates,"timestamp":f"{datetime.now(timezone.utc).strftime('%H:%M:%S')} / {eat_hour}:00 EAT","ai_analyst":f"ENGINE {bos_type} Bull {int(score_buy*100)}% Bear {int(score_sell*100)}%","invalidation":f"BUY <{bos_sell_level:.0f} | SELL >{bos_buy_level:.0f}","feed_status":feed_status,"ntfy_configured":bool(NTFY_TOPIC),"session":sess_name}

def alert_loop():
    sent=set()
    while True:
        try:
            time.sleep(30)
            if not NTFY_TOPIC: continue
            price=get_gold_price()
            if price:
                for a in list(price_alerts):
                    k=f"{a.get('user_id')}-{a.get('price')}"
                    if abs(price-float(a.get('price',0)))<2 and k not in sent:
                        send_push("TILISI ALERT", f"XAUUSD hit ${price:.2f} | Alert ${float(a.get('price',0)):.2f} | Check MT5 now."); sent.add(k)
                data=v9_bos_engine(gold_price=price)
                if data.get("signal") in ("BUY","SELL") and data.get("notify_stage")=="CONFIRMED":
                    k=f"{data['signal']}-{data['bos_levels']['buy_trigger']}-{data['bos_levels']['sell_trigger']}"
                    if k!=_last_bos_key["key"]:
                        send_push(f"TILISI {data['signal']}", f"{data['signal']} CONFIRMED at ${price:.2f}\nBUY > {data['bos_levels']['buy_trigger']} | SELL < {data['bos_levels']['sell_trigger']}\nTap to open MT5.")
                        _last_bos_key["key"]=k
        except Exception as e: print(f"ALERT LOOP {e}")
threading.Thread(target=alert_loop, daemon=True).start()

def create_token(user_id): return jwt.encode({"user_id":user_id,"exp":datetime.now(timezone.utc)+timedelta(days=7)},app.config['SECRET_KEY'],algorithm="HS256")
def require_auth(f):
    @wraps(f)
    def decorated(*args,**kwargs):
        token=request.headers.get('Authorization','').replace('Bearer ','')
        if not token: return jsonify({"error":"Login required"}),401
        try: data=jwt.decode(token,app.config['SECRET_KEY'],algorithms=["HS256"]); request.user_id=data['user_id']
        except Exception: return jsonify({"error":"Invalid token"}),401
        return f(*args,**kwargs)
    return decorated
def require_subscription(f):
    @wraps(f)
    def decorated(*args,**kwargs):
        if FREE_TRIAL_MODE: return f(*args,**kwargs)
        conn=get_db(); user=conn.execute("SELECT * FROM users WHERE id=?",(request.user_id,)).fetchone(); conn.close()
        if not user: return jsonify({"error":"No user"}),401
        if (user['login_count'] or 0)<=FREE_LOGINS: return f(*args,**kwargs)
        if not user['subscription_until']: return jsonify({"error":"No subscription","need_pay":True,"login_count":user['login_count']}),402
        try:
            if datetime.fromisoformat(user['subscription_until'])<datetime.now(): return jsonify({"error":"Expired","need_pay":True,"login_count":user['login_count']}),402
        except Exception: return jsonify({"error":"No sub","need_pay":True}),402
        return f(*args,**kwargs)
    return decorated
def get_access_token():
    if not CONSUMER_KEY or not CONSUMER_SECRET: raise Exception("MPESA keys missing")
    b64=base64.b64encode(f"{CONSUMER_KEY}:{CONSUMER_SECRET}".encode()).decode()
    r=requests.get(f"{BASE_URL}/oauth/v1/generate?grant_type=client_credentials",headers={"Authorization":f"Basic {b64}",**UA},timeout=15); r.raise_for_status(); return r.json()["access_token"]

LOGIN_HTML = r"""<!DOCTYPE html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>TILISI - Login</title><style>
*{box-sizing:border-box}body{margin:0;font-family:system-ui,sans-serif;background:#05070f;color:#eef2ff;display:flex;min-height:100vh;align-items:center;justify-content:center;padding:16px}
.card{width:100%;max-width:380px;background:linear-gradient(145deg,rgba(255,255,255,.12),rgba(255,255,255,.04));border:1px solid rgba(255,255,255,.16);border-radius:20px;padding:24px;box-shadow:0 10px 30px rgba(0,0,0,.35)}
h1{margin:0 0 6px}.gold{color:#ffd700}input{width:100%;padding:13px;border-radius:12px;border:1px solid rgba(255,255,255,.2);background:rgba(0,0,0,.35);color:#fff;margin:8px 0}
button{width:100%;padding:13px;border:0;border-radius:14px;font-weight:900;cursor:pointer;margin-top:8px}.small{font-size:12px;color:#9aa7c7;text-align:center;margin-top:10px}
</style></head><body><div class="card"><h1>✦ TILISI <span class="gold">GOLD BI</span></h1><p class="small">Login to enter the dashboard. This IS the door.</p>
<input id="phone" placeholder="Phone 07..."><input id="pass" type="password" placeholder="Password">
<button onclick="go('login')" style="background:#ffd700;color:#000">LOGIN → ENTER DASHBOARD</button>
<button onclick="go('register')" style="background:rgba(255,255,255,.12);color:#fff">REGISTER</button>
<div class="small" id="msg"></div><div class="small">Till 6899566 • Free trial ON</div></div>
<script>async function go(m){const phone=document.getElementById('phone').value;const password=document.getElementById('pass').value;
const r=await fetch('/api/auth/'+m,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({phone,password})});const d=await r.json();
if(d.token){localStorage.setItem('tilisi_token',d.token);location.href='/dashboard';}else document.getElementById('msg').textContent=d.error||'Failed';}</script></body></html>"""

DASH_HTML = r"""<!DOCTYPE html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>TILISI Dashboard</title><style>
*{box-sizing:border-box}body{margin:0;font-family:system-ui,sans-serif;background:#05070f;color:#eef2ff;padding:14px}.wrap{max-width:520px;margin:0 auto}
.brand{display:flex;justify-content:space-between;align-items:center}.pill{font-size:11px;padding:5px 10px;border-radius:999px;background:rgba(255,255,255,.08);border:1px solid rgba(255,255,255,.14)}
.card{background:linear-gradient(145deg,rgba(255,255,255,.12),rgba(255,255,255,.04));border:1px solid rgba(255,255,255,.16);border-radius:20px;padding:16px;margin:12px 0;backdrop-filter:blur(12px);box-shadow:0 10px 30px rgba(0,0,0,.35)}
.card.feeddown{border-color:#ff5252;background:linear-gradient(145deg,rgba(255,82,82,.22),rgba(255,82,82,.05))}
.banner{display:none;background:#ff5252;color:#fff;border-radius:12px;padding:12px;text-align:center;font-weight:800}.banner.show{display:block}
.price{font-size:42px;font-weight:900}.muted{color:#9aa7c7;font-size:13px}.row{display:flex;gap:10px}.big{font-size:26px;font-weight:800}
.wait{color:#ffc107}.buy{color:#00e676}.sell{color:#ff5252}.gold{color:#ffd700}
.gate{display:flex;justify-content:space-between;padding:10px 0;border-bottom:1px solid rgba(255,255,255,.08);font-size:13px}
.badge{padding:4px 10px;border-radius:999px;font-size:11px;font-weight:800}.PASS{background:rgba(0,230,118,.18);color:#00e676}.FAIL{background:rgba(255,82,82,.18);color:#ff5252}.WAITB{background:rgba(255,193,7,.18);color:#ffc107}
button{padding:12px;border:0;border-radius:14px;font-weight:900;cursor:pointer}.small{font-size:12px;color:#9aa7c7}
.btn-buy{background:#00e676;color:#000;flex:1}.btn-wait{background:#ffc107;color:#000;flex:1}.btn-sell{background:#ff5252;color:#fff;flex:1}
.btn-gold{background:#ffd700;color:#000;width:100%}.btn-ghost{background:rgba(255,255,255,.12);color:#fff;width:100%}
/* SPEEDOMETER - same TILISI colors */
.gauge-wrap{text-align:center;margin:6px 0 2px}.gauge{width:260px;height:150px;margin:0 auto;position:relative}.gauge svg{width:100%;height:100%;overflow:visible}.needle{transform-origin:130px 130px;transition:transform .6s ease}.gauge-labels{display:flex;justify-content:space-between;font-size:12px;font-weight:900;margin-top:-8px}.gauge-value{font-size:13px;color:#9aa7c7}
</style></head><body><div class="wrap"><div class="brand"><b>✦ TILISI <span class="gold">GOLD BI</span></b><span><span class="pill" id="clock">--</span> <button onclick="logout()" style="background:rgba(255,255,255,.12);color:#fff">Logout</button></span></div>
<div class="banner" id="feedBanner">⚠️ FEED DOWN — CHECK MT5<br><span style="font-weight:400;font-size:12px">Last good price below is NOT live.</span></div>
<div class="card" id="priceCard"><div class="muted">XAUUSD • <span id="liveLabel">LIVE</span> • <span id="srcLabel"></span></div><div class="price" id="goldPrice">--</div><div class="muted" id="staleLine">Connecting…</div>
<div class="row" style="margin-top:12px"><div><div class="muted">DXY</div><b id="dxyVal">—</b></div><div><div class="muted">RSI</div><b id="rsiVal">—</b></div><div><div class="muted">SESSION</div><b id="asiaVal">—</b></div></div></div>
<div class="card"><div class="muted">SIGNAL</div><div class="big"><span id="signalVal" class="wait">WAIT</span> • <span id="confVal">0%</span></div><div class="muted" id="engineNote">Waiting…</div><div class="small" id="invalidation">—</div>
<div class="gauge-wrap"><div class="gauge"><svg viewBox="0 0 260 150"><path d="M 20 130 A 110 110 0 0 1 240 130" fill="none" stroke="#222a3a" stroke-width="18" stroke-linecap="round"/><path d="M 20 130 A 110 110 0 0 1 95 30" fill="none" stroke="#ff5252" stroke-width="18" stroke-linecap="round"/><path d="M 95 30 A 110 110 0 0 1 165 30" fill="none" stroke="#ffc107" stroke-width="18"/><path d="M 165 30 A 110 110 0 0 1 240 130" fill="none" stroke="#00e676" stroke-width="18" stroke-linecap="round"/><g id="needle" class="needle"><line x1="130" y1="130" x2="130" y2="42" stroke="#fff" stroke-width="4" stroke-linecap="round"/><circle cx="130" cy="130" r="10" fill="#ffd700"/><circle cx="130" cy="130" r="4" fill="#05070f"/></g></svg></div><div class="gauge-labels"><span class="sell">SELL</span><span class="wait">WAIT</span><span class="buy">BUY</span></div><div class="gauge-value" id="gaugeVal">Score 0</div></div>
<div class="row" style="margin-top:14px">
<button class="btn-buy" onclick="openMT5('BUY')">BUY ↗ MT5</button>
<button class="btn-wait" onclick="openMT5('WAIT')">WAIT ⏸ MT5</button>
<button class="btn-sell" onclick="openMT5('SELL')">SELL ↘ MT5</button>
</div>
</div>
<div class="card"><b>BOS LEVELS</b><div class="row" style="margin-top:8px"><div><div class="muted">BUY &gt;</div><b class="buy" id="bosBuy">—</b></div><div><div class="muted">SELL &lt;</div><b class="sell" id="bosSell">—</b></div></div></div>
<div class="card"><b>GATES</b><div id="gates">Loading…</div></div>
<div class="card"><b>🔔 NOTIFICATIONS — ntfy</b><div class="small" id="ntfyState">Checking…</div>
<div class="row" style="margin-top:10px"><button class="btn-gold" onclick="testPush()">🔔 Test ntfy Notification</button></div>
<div class="row" style="margin-top:8px"><button class="btn-ghost" onclick="setAlert()">+ Set Price Alert at Current Price</button></div>
</div>
<div class="card"><b>FEED HEALTH</b><div class="small" id="feeds">—</div><button onclick="refresh()" style="background:#ffd700;color:#000;margin-top:8px;width:100%">↻ Refresh now</button></div>
</div>
<script>
function logout(){localStorage.removeItem('tilisi_token');location.href='/';}
const token=localStorage.getItem('tilisi_token'); if(!token) location.href='/';
let lastData={};
function fmt(v){return (v===null||v===undefined)?'—':v} function money(v){return (v===null||v===undefined)?'--':'$'+Number(v).toLocaleString('en-US',{minimumFractionDigits:2,maximumFractionDigits:2})}
function staleText(s){if(s===null||s===undefined)return 'No live price yet';if(s<60)return 'Live • '+s+'s ago';return 'Last good '+Math.floor(s/60)+'m ago — NOT LIVE';}
function copyLevels(action){
  const txt = `TILISI ${action} | XAUUSD ${document.getElementById('goldPrice').textContent} | BUY > ${document.getElementById('bosBuy').textContent} | SELL < ${document.getElementById('bosSell').textContent} | ${document.getElementById('engineNote').textContent}`;
  try{ navigator.clipboard.writeText(txt); }catch(e){}
  return txt;
}
function openMT5(action){
  copyLevels(action);
  const isIOS = /iPad|iPhone|iPod/.test(navigator.userAgent);
  window.location.href = 'mt5://';
  setTimeout(()=>{
    if(isIOS) window.location.href='https://apps.apple.com/app/metatrader-5/id413251709';
    else window.location.href='https://play.google.com/store/apps/details?id=net.metaquotes.metatrader5';
  }, 1500);
}
async function testPush(){
  const r=await fetch('/api/test-push',{method:'POST',headers:{Authorization:'Bearer '+token}}); const d=await r.json();
  alert(d.message||'Sent - check ntfy in 2s');
}
async function setAlert(){
  const p=lastData.gold; if(!p){alert('No live price yet');return;}
  const r=await fetch('/api/alerts',{method:'POST',headers:{Authorization:'Bearer '+token,'Content-Type':'application/json'},body:JSON.stringify({price:p})});
  const d=await r.json(); alert(d.ok?`Alert set at $${p} - ntfy will fire when price hits it`:'Failed');
}
function setGauge(score){
  const s=Math.max(-100,Math.min(100,score||0));
  const angle=s*0.9; // -100 -> -90deg SELL, 0 -> 0 WAIT, +100 -> +90 BUY
  const n=document.getElementById('needle'); if(n) n.style.transform=`rotate(${angle}deg)`;
  const gv=document.getElementById('gaugeVal'); if(gv) gv.textContent='Score '+s+(s<=-30?' • SELL':s>=30?' • BUY':' • WAIT');
}
async function refresh(){try{
 const res=await fetch('/api/dashboard',{headers:{Authorization:'Bearer '+token}}); if(res.status===401){logout();return;}
 const d=await res.json(); lastData=d; const isDown=d.engine_status==='FEED_DOWN';
 document.getElementById('feedBanner').classList.toggle('show',isDown); document.getElementById('priceCard').classList.toggle('feeddown',isDown);
 document.getElementById('liveLabel').textContent=isDown?'NOT LIVE':'LIVE'; document.getElementById('liveLabel').style.color=isDown?'#ff5252':'#00e676';
 document.getElementById('srcLabel').textContent=d.gold_source?('via '+d.gold_source):''; document.getElementById('goldPrice').textContent=money(d.gold);
 document.getElementById('staleLine').textContent=isDown?staleText(d.gold_stale_seconds):'Live price from feed';
 document.getElementById('dxyVal').textContent=fmt(d.dxy); document.getElementById('rsiVal').textContent=fmt(d.rsi);
 const bl=d.bos_levels||{}; document.getElementById('asiaVal').textContent=(bl.high&&bl.low)?bl.low.toFixed(1)+' - '+bl.high.toFixed(1):'Forming…';
 const sig=isDown?'WAIT':(d.signal||'WAIT'); const el=document.getElementById('signalVal'); el.textContent=sig; el.className=sig==='BUY'?'buy':sig==='SELL'?'sell':'wait';
 document.getElementById('confVal').textContent=(isDown?0:(d.confidence||0))+'%'; document.getElementById('engineNote').textContent=d.engine_note||d.ai_analyst||'';
 document.getElementById('invalidation').textContent=d.invalidation||''; document.getElementById('bosBuy').textContent=bl.buy_trigger?money(bl.buy_trigger):'—'; document.getElementById('bosSell').textContent=bl.sell_trigger?money(bl.sell_trigger):'—';
 document.getElementById('clock').textContent=d.timestamp||'';
 setGauge(isDown?0:(d.gauge_score||0));
 document.getElementById('ntfyState').innerHTML = d.ntfy_configured ? '✅ ntfy configured — BOS + price alerts will fire' : '⚠️ NTFY_TOPIC not set in Render → set it to get notifications';
 document.getElementById('feeds').innerHTML=d.feed_status?Object.entries(d.feed_status).map(([k,v])=>k+': '+v).join('<br>'):'—';
 const g=d.gates||{}; document.getElementById('gates').innerHTML=Object.keys(g).length?Object.keys(g).map(k=>{const gg=g[k];return `<div class="gate"><span><b>${k}</b><br><span class="small">${gg.note||''}</span></span><span><span class="badge ${gg.buy_status==='PASS'?'PASS':gg.buy_status==='FAIL'?'FAIL':'WAITB'}>BUY ${gg.buy_status}</span> <span class="badge ${gg.sell_status==='PASS'?'PASS':gg.sell_status==='FAIL'?'FAIL':'WAITB'}>SELL ${gg.sell_status}</span></span></div>`}).join(''):'Gates unavailable — feed down.';
}catch(e){document.getElementById('engineNote').textContent='Cannot reach server.';}}
refresh(); setInterval(refresh,5000);
</script></body></html>"""

@app.route('/')
def index(): return Response(LOGIN_HTML, mimetype='text/html')
@app.route('/dashboard')
def dashboard_page(): return Response(DASH_HTML, mimetype='text/html')
@app.route('/health')
def health(): return jsonify({"status":"ok","version":"15.7 RENDER-PROOF","till":TILL_NUMBER,"time":datetime.now(timezone.utc).isoformat(),"last_gold":last_gold,"feed_status":feed_status,"ntfy_configured":bool(NTFY_TOPIC),"data_dir":DATA_DIR})
@app.route('/api/health/feeds')
def health_feeds():
    get_gold_price(); get_dxy()
    return jsonify({"last_gold":last_gold,"last_dxy":last_dxy,"feed_status":feed_status,"ntfy_configured":bool(NTFY_TOPIC),"tip":"If gold-api FAILs but goldprice.org OKs, app still works. If all FAIL on Render only, Render IP blocked - add GOLDAPI_KEY or move host."})
@app.route('/api/status')
def api_status(): return jsonify(v9_bos_engine())
@app.route('/api/test-push', methods=['POST'])
@require_auth
def test_push():
    ok = send_push("TILISI TEST", "If you see this in ntfy, notifications work. No Telegram needed.")
    return jsonify({"ok": ok, "message": "Sent - check ntfy in 2s" if ok else "NTFY_TOPIC not set in Render. Set it first."})
@app.route('/api/auth/register', methods=['POST'])
def register():
    data=request.get_json() or {}; phone=normalize_phone(data.get('phone','')); password=data.get('password'); email=data.get('email','')
    if not phone or not password: return jsonify({"error":"phone and password required"}),400
    conn=get_db()
    try:
        conn.execute("INSERT INTO users (phone,email,password,created_at,login_count) VALUES (?,?,?,?,?)",(phone,email,generate_password_hash(password),datetime.now().isoformat(),1)); conn.commit()
        user=conn.execute("SELECT id FROM users WHERE phone=?",(phone,)).fetchone(); token=create_token(user['id'])
        return jsonify({"message":"Registered","phone":phone,"token":token,"need_payment":False,"login_count":1,"free_mode":FREE_TRIAL_MODE,"free_logins":FREE_LOGINS})
    except sqlite3.IntegrityError: return jsonify({"error":"Phone exists, login"}),400
    finally: conn.close()
@app.route('/api/auth/login', methods=['POST'])
def login():
    data=request.get_json() or {}; raw=normalize_phone(data.get('phone','')); conn=get_db(); user=conn.execute("SELECT * FROM users WHERE phone=?",(raw,)).fetchone()
    if not user or not check_password_hash(user['password'], data.get('password','')): conn.close(); return jsonify({"error":"Invalid phone or password"}),401
    new_count=(user['login_count'] or 0)+1; conn.execute("UPDATE users SET login_count=? WHERE id=?",(new_count,user['id'])); conn.commit()
    user=conn.execute("SELECT * FROM users WHERE phone=?",(raw,)).fetchone(); conn.close(); token=create_token(user['id']); active=False
    if user['subscription_until']:
        try: active=datetime.fromisoformat(user['subscription_until'])>datetime.now()
        except Exception: pass
    if not active and not FREE_TRIAL_MODE and new_count>FREE_LOGINS:
        return jsonify({"token":token,"phone":user['phone'],"subscription_active":False,"need_payment":True,"login_count":new_count,"free_logins":FREE_LOGINS,"message":"Free trials ended. Pay to continue.","free_mode":FREE_TRIAL_MODE}),402
    msg=f"Login {new_count}/{FREE_LOGINS} free" if new_count<=FREE_LOGINS else "Free trial - Enjoy!"
    return jsonify({"token":token,"phone":user['phone'],"subscription_active":active or FREE_TRIAL_MODE,"subscription_until":user['subscription_until'],"need_payment":False,"login_count":new_count,"free_logins":FREE_LOGINS,"message":msg,"free_mode":FREE_TRIAL_MODE})
@app.route('/api/pay/stk', methods=['POST'])
def stk_push():
    data=request.get_json() or {}; phone=normalize_phone(data.get('phone',''))
    try: amount=int(data.get('amount',799))
    except Exception: return jsonify({"error":"Invalid amount"}),400
    if FREE_TRIAL_MODE: return jsonify({"success":False,"free_mode":True,"message":"FREE MODE - No STK needed."})
    try:
        access_token=get_access_token(); timestamp=datetime.now().strftime("%Y%m%d%H%M%S"); password=base64.b64encode(f"{SHORTCODE}{PASSKEY}{timestamp}".encode()).decode()
        payload={"BusinessShortCode":SHORTCODE,"Password":password,"Timestamp":timestamp,"TransactionType":"CustomerBuyGoodsOnline","Amount":amount,"PartyA":phone,"PartyB":TILL_NUMBER,"PhoneNumber":phone,"CallBackURL":CALLBACK_URL,"AccountReference":f"TILISI{amount}","TransactionDesc":f"Tilisi {amount}"}
        r=requests.post(f"{BASE_URL}/mpesa/stkpush/v1/processquery",json=payload,headers={"Authorization":f"Bearer {access_token}",**UA},timeout=20)
        return jsonify({"daraja":r.json(),"status":r.status_code,"phone":phone,"amount":amount})
    except Exception as e: return jsonify({"error":str(e)}),500
@app.route('/api/alerts', methods=['GET','POST'])
@require_auth
def alerts():
    global price_alerts
    if request.method=='POST':
        d=request.get_json() or {}
        try: price=float(d.get('price',0))
        except Exception: return jsonify({"error":"Invalid price"}),400
        price_alerts.append({"user_id":request.user_id,"price":price,"created":datetime.now().isoformat()}); save_json(PRICE_ALERTS_FILE,price_alerts)
        return jsonify({"ok":True,"alerts":price_alerts[-5:]})
    return jsonify({"alerts":[a for a in price_alerts if a['user_id']==request.user_id]})
@app.route('/api/c2b/register', methods=['GET','POST'])
def c2b_register():
    try:
        token=get_access_token(); payload={"ShortCode":STORE_NUMBER,"ResponseType":"Completed","ConfirmationURL":C2B_CONFIRMATION_URL,"ValidationURL":C2B_VALIDATION_URL}
        r=requests.post(f"{BASE_URL}/mpesa/c2b/v1/registerurl",json=payload,headers={"Authorization":f"Bearer {token}",**UA},timeout=20)
        return jsonify({"sent":payload,"daraja":r.json(),"status":r.status_code})
    except Exception as e: return jsonify({"error":str(e)}),500
@app.route('/api/c2b/validation', methods=['POST'])
def c2b_validation(): return jsonify({"ResultCode":0,"ResultDesc":"Accepted"})
@app.route('/api/c2b/confirmation', methods=['POST'])
def c2b_confirmation():
    data=request.get_json() or {}
    try:
        trans_id=data.get('TransID'); trans_amount=data.get('TransAmount'); phone=data.get('MSISDN')
        if not trans_id or not phone: return jsonify({"ResultCode":0,"ResultDesc":"Accepted"})
        amount=int(float(trans_amount or 0)); conn=get_db()
        if conn.execute("SELECT * FROM payments WHERE mpesa_receipt=?",(trans_id,)).fetchone(): conn.close(); return jsonify({"ResultCode":0,"ResultDesc":"Already processed"})
        user=conn.execute("SELECT * FROM users WHERE phone=?",(phone,)).fetchone()
        if not user:
            conn.execute("INSERT INTO users (phone,password,created_at,login_count) VALUES (?,?,?,?)",(phone,generate_password_hash(phone[-4:]),datetime.now().isoformat(),0)); conn.commit(); user=conn.execute("SELECT * FROM users WHERE phone=?",(phone,)).fetchone()
        days=30 if amount>=1500 else 7
        if amount<100: days=1
        until=datetime.now()+timedelta(days=days)
        conn.execute("INSERT INTO payments (user_id,phone,amount,mpesa_receipt,status,created_at) VALUES (?,?,?,?,?,?)",(user['id'],phone,amount,trans_id,'COMPLETED',datetime.now().isoformat()))
        conn.execute("UPDATE users SET subscription_until=?, is_active=1 WHERE id=?",(until.isoformat(),user['id'])); conn.commit(); conn.close()
        subs_db[phone]=until.isoformat(); save_json(SUBS_FILE,subs_db); broadcast_notification(phone,amount,trans_id,days)
    except Exception as e: print(f"C2B CONF ERROR {e}")
    return jsonify({"ResultCode":0,"ResultDesc":"Accepted"})
@app.route('/api/notifications/latest', methods=['GET'])
def latest_notification():
    phone=request.args.get('phone','')
    if not phone: return jsonify({"active":FREE_TRIAL_MODE,"free_mode":FREE_TRIAL_MODE,"free_logins":FREE_LOGINS})
    phone=normalize_phone(phone); conn=get_db(); user=conn.execute("SELECT * FROM users WHERE phone=?",(phone,)).fetchone(); conn.close()
    if FREE_TRIAL_MODE: return jsonify({"active":True,"free_mode":True,"login_count":user['login_count'] if user else 0,"free_logins":FREE_LOGINS})
    if not user: return jsonify({"active":False,"until":None,"phone":phone,"latest_notification":None,"login_count":0,"free_logins":FREE_LOGINS})
    active=False
    if user['subscription_until']:
        try: active=datetime.fromisoformat(user['subscription_until'])>datetime.now()
        except Exception: pass
    latest = notif_db[-1] if notif_db else None
    return jsonify({"active":active,"until":user['subscription_until'],"phone":phone,"latest_notification":latest,"login_count":user['login_count'],"free_logins":FREE_LOGINS})
@app.route('/api/my-subscription', methods=['GET'])
@require_auth
def my_sub():
    conn=get_db(); user=conn.execute("SELECT * FROM users WHERE id=?",(request.user_id,)).fetchone(); conn.close()
    if not user: return jsonify({"active":False}),404
    lc=user['login_count'] or 0
    if FREE_TRIAL_MODE: return jsonify({"active":True,"free_mode":True,"login_count":lc,"free_logins":FREE_LOGINS,"message":f"FREE TRIAL - Login {lc}/{FREE_LOGINS}"})
    active=False
    if lc<=FREE_LOGINS: active=True
    elif user['subscription_until']:
        try: active=datetime.fromisoformat(user['subscription_until'])>datetime.now()
        except Exception: pass
    return jsonify({"active":active,"until":user['subscription_until'],"phone":user['phone'],"login_count":lc,"free_logins":FREE_LOGINS})
@app.route('/api/dashboard', methods=['GET'])
@require_auth
@require_subscription
def dashboard(): return jsonify(v9_bos_engine())
@app.route('/api/callback', methods=['POST'])
def callback(): print(f"STK CALLBACK: {request.get_data()}"); return jsonify({"ResultCode":0,"ResultDesc":"Accepted"})
@app.route('/api/fcm/register', methods=['POST'])
def api_fcm_reg():
    global fcm_tokens; token=(request.json or {}).get('token')
    if token and token not in fcm_tokens: fcm_tokens.append(token); save_json(FCM_FILE,fcm_tokens)
    return jsonify({"ok":True})
@app.route('/api/ping')
def ping(): return jsonify({"pong": True, "time": datetime.now(timezone.utc).isoformat()})
if __name__ == '__main__':    
    app.run(host='0.0.0.0', port=int(os.environ.get("PORT", 10000)))
