# -*- coding: utf-8 -*-
"""
Мост «Такси Рождествено»: Firebase RTDB -> бот MAX (Render-версия).

Что делает:
  1. Логинится в Firebase как служебный диспетчер (BOT_UID берём из
     localId ответа signInWithPassword, резерв — env FB_BOT_UID).
  2. Каждые ~8 сек читает taxi_rozh/orders и рассылает новые заказы
     всем водителям, которые нажали «Старт» у бота (лимит MAX:
     2 сообщения/сек в один диалог — пауза + ретраи, заказ не теряется).
  3. Забирает обновления из MAX (/updates С MARKER) и ловит:
     «Старт» (bot_started и message_created "/start") — подписка,
     bot_stopped/dialog_removed/bot_removed — отписка,
     dialog_muted/dialog_unmuted — флаг «не тревожить».
  4. Состояние (подписчики, marker, seen, watermark) персистит в
     Firebase: taxi_users/<BOT_UID>/maxSubs и .../maxState — переживает
     рестарт/деплой/сон Render Free. state.json — локальный кэш/fallback.
  5. Поднимает крошечный HTTP-сервер /healthz (Render требует открытый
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
ORDERS_SEC = int(env("ORDERS_SEC", CFG.get("poll", {}).get("ordersSec", 8)))
UPD_TIMEOUT = int(CFG.get("poll", {}).get("updatesTimeoutSec", 8))

SEND_RETRY = 2          # попыток отправить одному подписчику
SEND_PAUSE = 0.5        # пауза между диалогами (лимит MAX: 2 msg/сек)
SEEN_LIMIT = 200        # сколько последних ключей заказов хранить

STATE_PATH = os.path.join(BASE_DIR, "state.json")

def load_state():
    try:
        with open(STATE_PATH, encoding="utf-8") as f:
            st = json.load(f)
        # миграция старого формата {uid: число} -> {uid: {t, muted}}
        chats = st.get("chats") or {}
        fixed = {}
        for k, v in chats.items():
            fixed[str(k)] = v if isinstance(v, dict) else {"t": int(v or 0), "muted": 0}
        st["chats"] = fixed
        st.setdefault("marker", 0)
        st.setdefault("seen", [])
        st.setdefault("wm", 0)
        st.setdefault("bootstrapped", False)
        return st
    except Exception:
        return {"marker": 0, "seen": [], "chats": {}, "wm": 0, "bootstrapped": False}

def save_state_local(st):
    try:
        tmp = STATE_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(st, f, ensure_ascii=False)
        os.replace(tmp, STATE_PATH)
    except Exception as e:
        log(f"save_state_local: {e!r}")

ST = load_state()

# ---------------- Firebase ----------------
_tok = {"value": None, "exp": 0, "uid": None}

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
    _tok["uid"] = r.get("localId") or env("FB_BOT_UID", None)
    log("Firebase: вход выполнен")
    return _tok["value"]

def bot_uid():
    if _tok["uid"]:
        return _tok["uid"]
    try:
        fb_idtoken()
    except Exception as e:
        log(f"bot_uid: логин не удался: {e!r}")
    return _tok["uid"] or ""

class FbError(Exception):
    pass

def fb_get(path):
    """Читает узел RTDB. None — только пустой узел (HTTP 200 null/{}); при ошибке чтения бросает FbError."""
    try:
        url = f"{DB_URL}/{path.lstrip('/')}.json?auth={fb_idtoken()}"
        raw = urllib.request.urlopen(url, timeout=25, context=_SSL_CTX).read().decode()
    except urllib.error.HTTPError as e:
        log(f"fb_get {path}: HTTP {e.code} {e.read()[:150]}")
        raise FbError(f"fb_get {path}: HTTP {e.code}")
    except Exception as e:
        log(f"fb_get {path}: {e!r}")
        raise FbError(f"fb_get {path}: {e!r}")
    raw = raw.strip()
    if raw in ("", "null", "{}"):
        return None
    try:
        return json.loads(raw)
    except Exception as e:
        log(f"fb_get {path}: bad json {e!r}")
        raise FbError(f"fb_get {path}: bad json {e!r}")

def _fb_write(method, path, obj):
    try:
        url = f"{DB_URL}/{path.lstrip('/')}.json?auth={fb_idtoken()}"
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(url, data=data, method=method,
                                     headers={"Content-Type": "application/json"})
        urllib.request.urlopen(req, timeout=25, context=_SSL_CTX).read()
        return True
    except urllib.error.HTTPError as e:
        log(f"fb_{method.lower()} {path}: HTTP {e.code} {e.read()[:150]}")
        return False
    except Exception as e:
        log(f"fb_{method.lower()} {path}: {e!r}")
        return False

def fb_put(path, obj):
    return _fb_write("PUT", path, obj)

def fb_patch(path, obj):
    """multi-path PATCH (атомарное обновление нескольких детей узла) — для save_state."""
    return _fb_write("PATCH", path, obj)

def _fb_state_obj(st):
    seen = list(st.get("seen") or [])[:SEEN_LIMIT]
    return {
        "marker": int(st.get("marker") or 0),
        "seen": seen if seen else None,
        "wm": int(st.get("wm") or 0),
        "bootstrapped": bool(st.get("bootstrapped", False)),
    }

def save_state(st):
    uid = None
    try:
        uid = bot_uid()
    except Exception:
        pass
    ok = False
    if uid:
        # один multi-path PATCH на /taxi_users/<uid>: maxState и maxSubs атомарно
        payload = {"maxState": _fb_state_obj(st), "maxSubs": st.get("chats") or None}
        ok = fb_patch(f"taxi_users/{uid}", payload)
    if not ok:
        save_state_local(st)

def load_state_fb():
    """Загружаем состояние из Firebase (если есть) поверх локального.
    False — ошибка чтения (ST не тронут, состояние в FB перезаписывать нельзя)."""
    global ST
    uid = bot_uid()
    if not uid:
        log("FB_BOT_UID неизвестен — Firebase-состояние недоступно")
        return False
    try:
        ms = fb_get(f"taxi_users/{uid}/maxState")
        subs = fb_get(f"taxi_users/{uid}/maxSubs")
    except FbError as e:
        log(f"load_state_fb: ошибка чтения состояния из Firebase: {e}")
        return False
    if ms is None and subs is None:
        log(f"В Firebase нет состояния (taxi_users/{uid}) — старт с нуля; локальный кэш: "
            f"marker={ST.get('marker')}, подписчиков={len(ST.get('chats', {}))}")
        return True
    st = {"marker": 0, "seen": [], "chats": {}, "wm": 0, "bootstrapped": False}
    if isinstance(ms, dict):
        st["marker"] = int(ms.get("marker") or 0)
        st["seen"] = list(ms.get("seen") or [])[:SEEN_LIMIT]
        st["wm"] = int(ms.get("wm") or 0)
        st["bootstrapped"] = bool(ms.get("bootstrapped"))
    if isinstance(subs, dict):
        for k, v in subs.items():
            if isinstance(v, dict):
                st["chats"][str(k)] = {"t": int(v.get("t") or 0), "muted": 1 if v.get("muted") else 0}
            else:
                st["chats"][str(k)] = {"t": int(v or 0), "muted": 0}
    ST = st
    log(f"Состояние из Firebase: подписчиков={len(st['chats'])}, marker={st['marker']}, "
        f"seen={len(st['seen'])}, bootstrapped={st['bootstrapped']}")
    return True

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
    try:
        marker = int(ST.get("marker") or 0)
    except Exception:
        marker = 0
    if marker:
        return max_call("GET", f"/updates?timeout={UPD_TIMEOUT}&marker={marker}", timeout=UPD_TIMEOUT + 20)
    return max_call("GET", f"/updates?timeout={UPD_TIMEOUT}", timeout=UPD_TIMEOUT + 20)

def max_send(user_id, text):
    return max_call("POST", f"/messages?user_id={user_id}", {"text": text, "notify": True})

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
    comment = str(o.get("comment") or "").strip()
    if comment:
        parts.append(f"Комментарий: {comment[:200]}")
    parts.append(f"Заявка #{key}")
    return "\n".join(parts)

def _created(o):
    if not isinstance(o, dict):
        return None
    v = o.get("created")
    if v is None or isinstance(v, bool):
        return None
    try:
        return int(v)
    except Exception:
        return None

def poll_orders():
    try:
        orders = fb_get("taxi_rozh/orders")
    except FbError as e:
        log(f"poll_orders: ошибка чтения заказов — цикл пропущен: {e}")
        return
    if orders is None:
        orders = {}
    if not isinstance(orders, dict):
        return
    keys = {k for k in orders.keys() if not k.startswith("_")}
    seen = set(ST.get("seen", []))
    if not ST.get("bootstrapped"):
        wm = 0
        for k in keys:
            c = _created(orders.get(k))
            if c is not None and c > wm:
                wm = c
        ST["seen"] = sorted(keys)[-SEEN_LIMIT:]
        ST["wm"] = wm
        ST["bootstrapped"] = True
        save_state(ST)
        log(f"Первый прогон: запомнено {len(ST['seen'])} заказов, watermark={wm}")
        return
    try:
        wm = int(ST.get("wm") or 0)
    except Exception:
        wm = 0
    new_keys = []
    skip_no_created = []
    for k in sorted(keys - seen):
        c = _created(orders.get(k))
        if c is None:
            log(f"Заказ {k}: нет created — пропускаю (консервативно)")
            skip_no_created.append(k)
            continue
        if c <= wm:
            continue
        new_keys.append((k, c))
    if skip_no_created:
        seen.update(skip_no_created)
        ST["seen"] = sorted(seen)[-SEEN_LIMIT:]
        save_state(ST)
    delivered = 0
    wm_blocked = False  # после первого провала в цикле wm не двигаем: недоставленный заказ не должен «сгореть»
    for k, created in new_keys:
        o = orders.get(k)
        text = fmt_order(k, o)
        chats = {u: c for u, c in ST.get("chats", {}).items()
                 if not (isinstance(c, dict) and c.get("muted"))}
        if not chats:
            log("Новый заказ, но подписчиков пока нет — пропускаю")
            seen.add(k)
            ST["seen"] = sorted(seen)[-SEEN_LIMIT:]
            ST["wm"] = max(wm, created)
            wm = ST["wm"]
            save_state(ST)
            continue
        sent = 0
        for uid in chats:
            ok_sent = False
            for attempt in range(SEND_RETRY):
                r = max_send(uid, text)
                if isinstance(r, dict):
                    ok_sent = True
                    break
                if attempt + 1 < SEND_RETRY:
                    time.sleep(SEND_PAUSE)
            if ok_sent:
                sent += 1
            time.sleep(SEND_PAUSE)  # лимит MAX: 2 сообщения/сек в диалог
        delivered += sent
        log(f"Заказ {k}: разослан {sent}/{len(chats)} водителям")
        if sent > 0:
            seen.add(k)
            ST["seen"] = sorted(seen)[-SEEN_LIMIT:]
            if not wm_blocked:
                ST["wm"] = max(wm, created)
                wm = ST["wm"]
            save_state(ST)
        else:
            wm_blocked = True
        # если sent==0 — заказ НЕ помечаем: попробуем на следующем цикле
    if delivered:
        log(f"За цикл доставлено заказов: {delivered}")

# ---------------- Updates (Старт/стоп от водителей) ----------------
_seen_mids = []  # дедуп message_created в рамках процесса

def _remember_mid(mid):
    if not mid:
        return
    if mid in _seen_mids:
        return
    _seen_mids.append(mid)
    while len(_seen_mids) > 200:
        _seen_mids.pop(0)

def _subscribe(uid, source):
    if not uid:
        return
    uid = str(uid)
    ch = ST["chats"].get(uid)
    if not ch or not isinstance(ch, dict):
        ST["chats"][uid] = {"t": int(time.time()), "muted": 0}
        save_state(ST)
        r = max_send(uid, "Вы подписаны на уведомления Такси Рождествено. "
                          "О новых заказах сообщу здесь 🚕")
        if not isinstance(r, dict):
            log(f"welcome до {uid} не дошёл (ответ пуст)")
        log(f"Новый подписчик ({source}): {uid}")
    else:
        if ch.get("muted"):
            ch["muted"] = 0
            save_state(ST)
        log(f"Повторный «Старт» от {uid} — уже подписан")

def _unsubscribe(uid, source):
    if not uid:
        return
    uid = str(uid)
    if uid in ST["chats"]:
        del ST["chats"][uid]
        save_state(ST)
        log(f"Подписчик удалён ({source}): {uid}")

def _uid_from_upd(upd):
    u = upd.get("user") or {}
    if isinstance(u, dict) and u.get("user_id"):
        return u["user_id"]
    ci = upd.get("chat_info") or {}
    if isinstance(ci, dict):
        rec = ci.get("recipient") or {}
        if isinstance(rec, dict) and rec.get("user_id"):
            return rec["user_id"]
        if ci.get("chat_id"):
            return ci["chat_id"]
    return upd.get("chat_id")

def poll_updates():
    r = max_updates()
    if not r:
        return
    for upd in (r.get("updates") or []):
        ut = upd.get("update_type")
        if ut == "message_created":
            msg = upd.get("message") or {}
            if not isinstance(msg, dict):
                msg = {}
            sender = msg.get("sender") or {}
            uid = sender.get("user_id") if isinstance(sender, dict) else None
            body = msg.get("body") if isinstance(msg.get("body"), dict) else {}
            mid = str(body.get("mid") or msg.get("msg_id") or "")
            try:
                text = ((msg.get("body") or {}).get("text") or "").strip().lower()
            except Exception:
                text = ""
            if mid:
                if mid in _seen_mids:
                    continue
                _remember_mid(mid)
            if uid and text in ("/start", "start", "старт"):
                _subscribe(uid, "message_created")
        elif ut == "bot_started":
            _subscribe(_uid_from_upd(upd), "bot_started")
        elif ut in ("bot_stopped", "dialog_removed", "bot_removed"):
            _unsubscribe(_uid_from_upd(upd), ut)
        elif ut in ("dialog_muted", "dialog_unmuted"):
            uid = _uid_from_upd(upd)
            if uid and str(uid) in ST["chats"]:
                ST["chats"][str(uid)]["muted"] = 1 if ut == "dialog_muted" else 0
                save_state(ST)
                log(f"dialog_muted/unmuted {uid}: muted={ST['chats'][str(uid)]['muted']}")
    if r.get("marker") is not None:
        try:
            ST["marker"] = int(r["marker"])
        except Exception:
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
    try:
        test = fb_get("taxi_rozh/orders")
        if test is None:
            log("В базе пока нет заказов (taxi_rozh/orders пуст)")
        else:
            log(f"База читается, заказов сейчас: {len(test) if isinstance(test, dict) else 0}")
    except FbError as e:
        log(f"ОШИБКА: база не читается: {e}. Проверь: бот-диспетчер одобрен (status ok, role disp)?")
    for _attempt in range(6):
        if load_state_fb():
            break
        log("Не удалось загрузить состояние из Firebase — повтор через 5 с")
        time.sleep(5)
    else:
        log("ОШИБКА: состояние из Firebase не загружено — выходим, чтобы не затереть подписчиков")
        sys.exit(1)
    t_orders = 0
    while True:
        now = time.time()
        if now - t_orders >= ORDERS_SEC:
            poll_orders()
            t_orders = now
        poll_updates()
        time.sleep(1 + random.random())

if __name__ == "__main__":
    main()
