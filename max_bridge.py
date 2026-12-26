# -*- coding: utf-8 -*-
"""
Мост «Такси Рождествено»: Firebase RTDB -> бот MAX (Render-версия).

Что делает:
  1. Логинится в Firebase как служебный диспетчер.
  2. Каждые ~20 сек читает taxi_rozh/orders и рассылает новые заказы
     всем водителям, которые нажали «Старт» у бота.
  3. Постоянно забирает обновления из MAX (/updates) и ловит «Старт»
     от водителей, запоминая их идентификаторы для рассылки.
  4. Поднимает крошечный HTTP-сервер /healthz (Render требует открытый
     порт, а пингеры держат бесплатный инстанс живым).

Секреты берутся из переменных окружения (если заданы), иначе из config.json:
  MAX_TOKEN, FB_BOT_EMAIL, FB_BOT_PASSWORD, FB_BOT_UID

Запуск:  python3 max_bridge.py   (Ctrl+C — остановка)
"""
import json, os, sys, time, random, threading
from http.server import BaseHTTPRequestHandler, HTTPServer
import urllib.request, urllib.parse, urllib.error
import ssl as _ssl
try:
    import certifi as _certifi
    _SSL_CTX = _ssl.create_default_context(cafile=_certifi.where())
except ImportError:
    _SSL_CTX = None

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CFG_PATH = os.path.join(BASE_DIR, "config.json")

def load_cfg():
    with open(CFG_PATH, encoding="utf-8") as f:
        return json.load(f)

CFG = load_cfg()

def env(name, default):
    v = os.environ.get(name)
    return v if v else default

API_KEY = env("FB_API_KEY", CFG["firebase"]["apiKey"])
DB_URL = env("FB_DB_URL", CFG["firebase"]["databaseURL"]).rstrip("/")
BOT_EMAIL = env("FB_BOT_EMAIL", CFG["firebase"]["botEmail"])
BOT_PASS = env("FB_BOT_PASSWORD", CFG["firebase"]["botPassword"])
MAX_TOKEN = env("MAX_TOKEN", CFG["max"]["token"])
API_BASE = env("MAX_API_BASE", CFG["max"].get("apiBase", "https://platform-api2.max.ru")).rstrip("/")
PORT = int(os.environ.get("PORT", "10000"))
ORDERS_SEC = int(CFG.get("poll", {}).get("ordersSec", 20))
UPD_TIMEOUT = int(CFG.get("poll", {}).get("updatesTimeoutSec", 8))

STATE_PATH = os.path.join(BASE_DIR, "state.json")

def load_state():
    try:
        with open(STATE_PATH, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {"marker": 0, "seen": [], "chats": {}}

def save_state(st):
    tmp = STATE_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(st, f, ensure_ascii=False)
    os.replace(tmp, STATE_PATH)

ST = load_state()

# ---------------- Firebase ----------------
_tok = {"value": None, "exp": 0}

def fb_idtoken():
    if _tok["value"] and time.time() < _tok["exp"] - 120:
        return _tok["value"]
    data = urllib.parse.urlencode({
        "key": API_KEY, "email": BOT_EMAIL, "password": BOT_PASS,
        "returnSecureToken": "true"}).encode()
    r = json.loads(urllib.request.urlopen(urllib.request.Request(
        "https://identitytoolkit.googleapis.com/v1/accounts:signInWithPassword",
        data=data), timeout=20, context=_SSL_CTX).read().decode())
    _tok["value"] = r["idToken"]
    _tok["exp"] = time.time() + int(r.get("expiresIn", "3600"))
    log("Firebase: вход выполнен")
    return _tok["value"]

def fb_get(path):
    url = f"{DB_URL}/{path.lstrip('/')}.json?auth={fb_idtoken()}"
    try:
        raw = urllib.request.urlopen(url, timeout=25, context=_SSL_CTX).read().decode()
        return json.loads(raw) if raw not in ("null", "", "{}") else None
    except urllib.error.HTTPError as e:
        log(f"fb_get {path}: HTTP {e.code} {e.read()[:150]}")
        return None
    except Exception as e:
        log(f"fb_get {path}: {e!r}")
        return None

# ---------------- MAX Bot API ----------------
def max_call(method, path, payload=None, timeout=20):
    req = urllib.request.Request(
        API_BASE + path,
        data=json.dumps(payload).encode("utf-8") if payload is not None else None,
        headers={"Authorization": MAX_TOKEN, "Content-Type": "application/json"},
        method=method)
    try:
        try:
            return json.loads(urllib.request.urlopen(req, timeout=timeout, context=_SSL_CTX).read().decode())
        except Exception as ssl_err:
            if "CERTIFICATE_VERIFY_FAILED" not in repr(ssl_err):
                raise
            log(f"MAX {path}: SSL-сертификат MAX не в certifi, повторяю без строгой проверки")
            ctx = _ssl._create_unverified_context()
            req2 = urllib.request.Request(
                API_BASE + path,
                data=json.dumps(payload).encode("utf-8") if payload is not None else None,
                headers={"Authorization": MAX_TOKEN, "Content-Type": "application/json"},
                method=method)
            return json.loads(urllib.request.urlopen(req2, timeout=timeout, context=ctx).read().decode())
    except urllib.error.HTTPError as e:
        log(f"MAX {path}: HTTP {e.code} {e.read()[:200]}")
        return None
    except Exception as e:
        log(f"MAX {path}: {e!r}")
        return None

def max_me():
    return max_call("GET", "/me")

def max_updates():
    return max_call("GET", f"/updates?timeout={UPD_TIMEOUT}", timeout=UPD_TIMEOUT + 20)

def max_send(user_id, text):
    return max_call("POST", f"/messages?user_id={user_id}", {"text": text})

# ---------------- Заказы ----------------
def fmt_order(key, o):
    if not isinstance(o, dict):
        return f"🚕 Новый заказ #{key}"
    addr = o.get("addr") or o.get("from") or o.get("ot") or ""
    dest = o.get("to") or o.get("dst") or ""
    price = o.get("price") or o.get("p") or o.get("cost") or ""
    parts = ["🚕 НОВЫЙ ЗАКАЗ"]
    if addr:  parts.append(f"Откуда: {addr}")
    if dest:  parts.append(f"Куда: {dest}")
    if price: parts.append(f"Цена: {price} ₽")
    if not addr and not dest and not price:
        snippet = json.dumps(o, ensure_ascii=False)[:300]
        parts.append(snippet)
    parts.append(f"Заявка #{key}")
    return "\n".join(parts)

def poll_orders():
    orders = fb_get("taxi_rozh/orders") or {}
    if not isinstance(orders, dict):
        return
    keys = set(orders.keys())
    seen = set(ST.get("seen", []))
    new_keys = keys - seen
    if not seen:
        ST["seen"] = sorted(keys)[-50:]
        save_state(ST)
        log(f"Первый прогон: запомнено {len(ST['seen'])} заказов")
        return
    for k in sorted(new_keys):
        text = fmt_order(k, orders[k])
        chats = ST.get("chats", {})
        if not chats:
            log("Новый заказ, но подписчиков пока нет — пропускаю")
        else:
            sent = 0
            for uid in chats:
                r = max_send(uid, text)
                if r and "__err__" not in r:
                    sent += 1
            log(f"Заказ {k}: разослан {sent}/{len(chats)} водителям")
        seen.add(k)
        ST["seen"] = sorted(seen)[-200:]
        save_state(ST)

# ---------------- Updates (Старт от водителей) ----------------
def poll_updates():
    r = max_updates()
    if not r:
        return
    for upd in r.get("updates", []):
        if upd.get("update_type") == "message_created":
            msg = (upd.get("payload") or {}).get("message") or {}
            sender = (msg.get("sender") or {})
            uid = sender.get("user_id")
            text = ((msg.get("body") or {}).get("text") or "").strip().lower()
            if uid and text in ("/start", "start", "старт"):
                ST["chats"][str(uid)] = time.time()
                save_state(ST)
                max_send(uid, "Вы подписаны на уведомления Такси Рождествено. "
                              "О новых заказах сообщу здесь 🚕")
                log(f"Новый подписчик: {uid}")
    if r.get("marker") is not None:
        ST["marker"] = r["marker"]
        save_state(ST)

# ---------------- HTTP health (для Render) ----------------
class Health(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"taxi bridge ok")
    def log_message(self, *a):
        pass

def start_health():
    srv = HTTPServer(("0.0.0.0", PORT), Health)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    log(f"Health-сервер на порту {PORT}")

# ---------------- Лог ----------------
def log(msg):
    print(time.strftime("%H:%M:%S"), msg, flush=True)

# ---------------- Главный цикл ----------------
def main():
    log("=== Мост MAX <-> Firebase запускается ===")
    start_health()
    me = max_me()
    if not me:
        log("ОШИБКА: токен MAX не принят. Проверь MAX_TOKEN")
        sys.exit(1)
    log(f"Бот: {me.get('first_name')} (id={me.get('user_id')}, ник {me.get('username')})")
    test = fb_get("taxi_rozh/orders")
    if test is None:
        log("ОШИБКА: база не читается. Проверь: бот-диспетчер одобрен (status ok, role disp)?")
    else:
        log(f"База читается, заказов сейчас: {len(test) if isinstance(test, dict) else 0}")
    t_orders = 0
    while True:
        now = time.time()
        if now - t_orders >= ORDERS_SEC:
            poll_orders()
            t_orders = now
        poll_updates()
        time.sleep(1 + random.random())

if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        log("Остановлено вручную")
