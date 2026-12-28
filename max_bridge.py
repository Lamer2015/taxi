# -*- coding: utf-8 -*-
"""
Мост «Такси Рождествено»: Firebase RTDB -> бот MAX + FCM web-push (Render-версия, v153; фикс v153-fix1).

Что делает:
  1. Логинится в Firebase как служебный диспетчер (BOT_UID берём из
     localId ответа signInWithPassword, резерв — env FB_BOT_UID).
  2. Каждые ~8 сек читает taxi_rozh/orders и рассылает новые заказы
     всем водителям, которые нажали «Старт» у бота (лимит MAX:
     2 сообщения/сек в один диалог — пауза + ретраи, заказ не теряется),
     и push по FCM-токенам из taxi_users/<uid>/fcmTokens (FCM HTTP v1,
     service-account из env FB_SERVICE_ACCOUNT_B64; push — дополнение к MAX).
  3. События MAX: режим poll (long polling /updates с MARKER) или
     webhook (POST /webhook; поллинг /updates отключён). Режим — config.json
     max.mode ("poll"|"webhook", по умолчанию poll) или env MAX_MODE.
     Секрет webhook — env WEBHOOK_SECRET (обязателен). Документированный MAX способ —
     заголовок X-Max-Bot-Api-Secret в каждом запросе (POST /subscriptions, поле secret,
     dev.max.ru/docs-api/methods/POST/subscriptions); мост дополнительно толерантно принимает
     X-Webhook-Secret, query ?secret=/?webhook_secret= и поля тела secret/webhook_secret.
     Без WEBHOOK_SECRET /webhook отвечает 403, мост остаётся в poll-режиме. При 403 в лог
     пишутся только ИМЕНА заголовков/query-параметров/ключей тела (значения не логируются).
     Ловит: «Старт» (bot_started и message_created "/start") — подписка,
     bot_stopped/dialog_removed/bot_removed — отписка,
     dialog_muted/dialog_unmuted — флаг «не тревожить».
  4. Состояние (подписчики, marker, seen, watermark, fcmDead) персистит в
     Firebase: taxi_users/<BOT_UID>/maxSubs, .../maxState, .../fcmDead —
     переживает рестарт/деплой/сон Render Free. state.json — локальный кэш/fallback.
  5. Поднимает HTTP-сервер: GET /healthz (пингеры) и POST /webhook (MAX).

Секреты берутся из переменных окружения (если заданы), иначе из config.json:
  MAX_TOKEN, FB_BOT_EMAIL, FB_BOT_PASSWORD, FB_BOT_UID,
  FB_SERVICE_ACCOUNT_B64 (base64 JSON service-account Firebase для FCM),
  WEBHOOK_SECRET (обязателен для webhook), MAX_MODE,
  VAPID_PRIVATE (в коде не используется: FCM HTTP v1 подписывает push сам;
               приватный ключ VAPID нужен для импорта пары в Firebase Console)
В файлы репозитория секреты не вносить. Мёртвые FCM-токены в чужих taxi_users/<uid>
мост НЕ удаляет (правила: бот не chief) — помечает их у себя в taxi_users/<BOT_UID>/fcmDead.

Запуск:  python3 max_bridge.py   (Ctrl+C — остановка)
"""
import json, os, sys, time, random, threading, base64, hashlib, hmac, queue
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
MAX_MODE = (env("MAX_MODE", CFG.get("max", {}).get("mode", "poll")) or "poll").strip().lower()
if MAX_MODE not in ("poll", "webhook"):
    MAX_MODE = "poll"

def _webhook_clean_secret(v):
    """v153-fix1: нормализация секрета из env — убираем пробелы/переводы строк и парные кавычки по краям
    (частая ошибка при вставке в Render). Секрет MAX — только A-Z, a-z, 0-9 и дефис, поэтому это безопасно."""
    s = str(v or "").strip()
    if len(s) >= 2 and s[0] == s[-1] and s[0] in ("'", '"'):
        s = s[1:-1].strip()
    return s

WEBHOOK_SECRET = env("WEBHOOK_SECRET", "")   # обязателен для webhook; значение не логировать
WEBHOOK_SECRET = _webhook_clean_secret(WEBHOOK_SECRET)   # v153-fix1: без случайных пробелов/кавычек по краям
if MAX_MODE == "webhook" and not WEBHOOK_SECRET:
    MAX_MODE = "poll"   # без WEBHOOK_SECRET /webhook отвечает 403 — остаёмся на поллинге
STATE_LOCK = threading.RLock()   # ST меняют и main-поток (заказы), и webhook-воркер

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
        st.setdefault("fcmDead", {})
        return st
    except Exception:
        return {"marker": 0, "seen": [], "chats": {}, "wm": 0, "bootstrapped": False, "fcmDead": {}}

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
        dead = fb_get(f"taxi_users/{uid}/fcmDead")
    except FbError as e:
        log(f"load_state_fb: ошибка чтения состояния из Firebase: {e}")
        return False
    dead = dead if isinstance(dead, dict) else {}
    if ms is None and subs is None:
        ST["fcmDead"] = dead
        log(f"В Firebase нет состояния (taxi_users/{uid}) — старт с нуля; локальный кэш: "
            f"marker={ST.get('marker')}, подписчиков={len(ST.get('chats', {}))}")
        return True
    st = {"marker": 0, "seen": [], "chats": {}, "wm": 0, "bootstrapped": False, "fcmDead": dead}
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

# ---------------- FCM push (web-push, v153) ----------------
# Service-account (секрет!) — только env Render: FB_SERVICE_ACCOUNT_B64 (base64 от JSON) или FB_SERVICE_ACCOUNT (сырой JSON).
# В репозиторий/файлы не попадает. VAPID public key — в index.html (константа FCM_VAPID_KEY).
# FCM HTTP v1, data-only сообщение: уведомление в фоне показывает sw.js (onBackgroundMessage).
_fcm_tok = {"value": None, "exp": 0, "key": None}

def fcm_service_account():
    b64 = env("FB_SERVICE_ACCOUNT_B64", "")
    if b64:
        try:
            raw = base64.b64decode(b64).decode("utf-8")
        except Exception as e:
            log(f"FCM: FB_SERVICE_ACCOUNT_B64 не декодируется: {e!r}")
            return None
    else:
        raw = env("FB_SERVICE_ACCOUNT", "")
    if not raw or not raw.strip():
        return None
    try:
        sa = json.loads(raw)
    except Exception as e:
        log(f"FCM: service-account не JSON: {e!r}")
        return None
    if not isinstance(sa, dict) or not sa.get("client_email") or not sa.get("private_key"):
        log("FCM: в service-account нет client_email/private_key")
        return None
    return sa

def fcm_enabled():
    return bool(env("FB_SERVICE_ACCOUNT_B64", "") or env("FB_SERVICE_ACCOUNT", ""))

def _b64u(b):
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode("ascii")

def _der_tlv(data, idx):
    tag = data[idx]; idx += 1
    l = data[idx]; idx += 1
    if l & 0x80:
        n = l & 0x7f
        l = int.from_bytes(data[idx:idx + n], "big"); idx += n
    return tag, data[idx:idx + l], idx + l

def _der_int(data, idx):
    tag, val, nxt = _der_tlv(data, idx)
    if tag != 0x02:
        raise ValueError("DER: not INTEGER")
    return int.from_bytes(val, "big"), nxt

def _rsa_key_from_pem(pem):
    """(n, e, d) из PEM private_key (PKCS#8 или PKCS#1) — чистая stdlib, без внешних библиотек."""
    lines = [x.strip() for x in str(pem).strip().splitlines() if x.strip() and not x.strip().startswith("-----")]
    der = base64.b64decode("".join(lines))
    tag, seq, _ = _der_tlv(der, 0)
    if tag != 0x30:
        raise ValueError("PEM: не SEQUENCE")
    t1, v1, i = _der_tlv(seq, 0)
    t2, v2, i2 = _der_tlv(seq, i)
    if t1 == 0x02 and t2 == 0x30:   # PKCS#8: version, AlgorithmIdentifier, OCTET STRING
        t3, v3, _ = _der_tlv(seq, i2)
        if t3 != 0x04:
            raise ValueError("PKCS#8: нет OCTET STRING")
        tag, seq, _ = _der_tlv(v3, 0)
        if tag != 0x30:
            raise ValueError("PKCS#8: нет RSAPrivateKey")
    ver, j = _der_int(seq, 0)
    n, j = _der_int(seq, j)
    e, j = _der_int(seq, j)
    d, j = _der_int(seq, j)
    return n, e, d

def _rsa_sign_sha256(n, d, msg):
    k = (n.bit_length() + 7) // 8
    h = hashlib.sha256(msg).digest()
    # DigestInfo (RFC 8017) для SHA-256 с NULL-параметрами
    di = bytes.fromhex("3031300d060960864801650304020105000420") + h
    ps = k - len(di) - 3
    if ps < 8:
        raise ValueError("RSA key too small")
    em = b"\x00\x01" + b"\xff" * ps + b"\x00" + di
    return pow(int.from_bytes(em, "big"), d, n).to_bytes(k, "big")

def fcm_jwt(sa):
    now = int(time.time())
    token_uri = sa.get("token_uri") or "https://oauth2.googleapis.com/token"
    hdr = _b64u(json.dumps({"alg": "RS256", "typ": "JWT"}, separators=(",", ":")).encode("utf-8"))
    clm = _b64u(json.dumps({"iss": sa["client_email"],
                            "scope": "https://www.googleapis.com/auth/firebase.messaging",
                            "aud": token_uri, "iat": now, "exp": now + 3600}, separators=(",", ":")).encode("utf-8"))
    signing_input = (hdr + "." + clm).encode("ascii")
    n, e, d = _rsa_key_from_pem(sa["private_key"])
    return hdr + "." + clm + "." + _b64u(_rsa_sign_sha256(n, d, signing_input))

def fcm_access_token():
    sa = fcm_service_account()
    if not sa:
        return None, None
    key = str(sa.get("client_email", "")) + "|" + hashlib.sha256(str(sa.get("private_key", "")).encode("utf-8")).hexdigest()[:16]
    if _fcm_tok["value"] and _fcm_tok["key"] == key and time.time() < _fcm_tok["exp"] - 120:
        return _fcm_tok["value"], sa
    try:
        token_uri = sa.get("token_uri") or "https://oauth2.googleapis.com/token"
        body = urllib.parse.urlencode({"grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
                                       "assertion": fcm_jwt(sa)}).encode()
        req = urllib.request.Request(token_uri, data=body,
                                     headers={"Content-Type": "application/x-www-form-urlencoded"}, method="POST")
        r = json.loads(urllib.request.urlopen(req, timeout=20, context=_SSL_CTX).read().decode())
        _fcm_tok.update(value=r["access_token"], exp=time.time() + int(r.get("expires_in", 3600)), key=key)
        return _fcm_tok["value"], sa
    except Exception as e:
        log(f"FCM: access_token не получен: {e!r}")
        return None, sa

def fcm_tok_hash(tok):
    return hashlib.sha256(str(tok).encode("utf-8")).hexdigest()[:16]

def collect_push_tokens():
    """Токены из taxi_users/<uid>/fcmTokens (ключ -> {token,t,ua}): [(uid,key,token,hash)] без мёртвых и дублей."""
    try:
        users = fb_get("taxi_users")
    except FbError as e:
        log(f"push: taxi_users не прочитан: {e}")
        return []
    if not isinstance(users, dict):
        return []
    dead = ST.get("fcmDead") or {}
    res = []
    seen = set()
    for uid_, u in users.items():
        if not isinstance(u, dict):
            continue
        ft = u.get("fcmTokens")
        if not isinstance(ft, dict):
            continue
        for key, rec in ft.items():
            if not isinstance(rec, dict):
                continue
            tok = rec.get("token")
            if not isinstance(tok, str) or len(tok) < 20:
                continue
            h = fcm_tok_hash(tok)
            if h in dead or h in seen:
                continue
            seen.add(h)
            res.append((str(uid_), str(key), tok, h))
    return res

_push_nosubs_log = {"t": None}   # v153-fix1: троттлинг лога «подписок пока нет» — не чаще раза в час

def push_no_subs_notice():
    """v153-fix1 (F2.1): новый заказ есть и FCM включён, но collect_push_tokens() вернул 0 токенов —
    пишем в лог один раз в час (не спамим каждый цикл), чтобы состояние было видно в логах Render.
    -> True, если строка реально залогирована."""
    now = time.time()
    t = _push_nosubs_log.get("t")
    if t is not None and (now - t) < 3600:
        return False
    _push_nosubs_log["t"] = now
    log("push: подписок пока нет (fcmTokens пусто) — push не отправляется")
    return True

def push_body_for(o):
    if not isinstance(o, dict):
        return "Новый заказ"
    a = o.get("addr") or o.get("from") or o.get("ot") or ""
    b = o.get("to") or o.get("dst") or ""
    price = o.get("price") or o.get("p") or o.get("cost") or ""
    route = (str(a) + " → " + str(b)) if (a or b) else "—"
    s = "Новый заказ: " + route
    if price != "":
        s += f", {price} ₽"
    return s

def _fcm_dead_from_error(code, err_text):
    """Признак неактивного токена: 410/404, NOT_FOUND/UNREGISTERED/INVALID_ARGUMENT, невалидный registration token."""
    if code in (404, 410):
        return True
    try:
        j = json.loads(err_text)
        err = j.get("error") or {}
        if str(err.get("status", "")).upper() in ("NOT_FOUND", "UNREGISTERED", "INVALID_ARGUMENT"):
            return True
        for det in (err.get("details") or []):
            if isinstance(det, dict) and str(det.get("errorCode", "")).upper() in ("UNREGISTERED", "INVALID_ARGUMENT"):
                return True
        msg_ = str(err.get("message", "")).lower()
        if code == 400 and ("registration token" in msg_ or "not a valid" in msg_):
            return True
    except Exception:
        pass
    return False

def fcm_send(token, title, body, data=None):
    """FCM HTTP v1, data-only (уведомление показывает sw.js). -> {ok, dead, code?, err?}"""
    at, sa = fcm_access_token()
    if not at or not sa:
        return {"ok": False, "dead": False, "err": "no-service-account"}
    project = sa.get("project_id") or ""
    if not project:
        return {"ok": False, "dead": False, "err": "no-project-id"}
    d = {str(k): str(v) for k, v in (data or {}).items()}
    d.setdefault("title", title); d.setdefault("body", body)
    payload = {"message": {"token": token, "data": d,
                           "android": {"priority": "high"},
                           "webpush": {"headers": {"Urgency": "high", "TTL": "600"}}}}
    req = urllib.request.Request(
        f"https://fcm.googleapis.com/v1/projects/{project}/messages:send",
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Authorization": "Bearer " + at, "Content-Type": "application/json"}, method="POST")
    try:
        urllib.request.urlopen(req, timeout=20, context=_SSL_CTX).read()
        return {"ok": True, "dead": False}
    except urllib.error.HTTPError as e:
        try:
            eb = e.read().decode("utf-8", "replace")
        except Exception:
            eb = ""
        if e.code == 401:
            _fcm_tok["value"] = None
        return {"ok": False, "dead": _fcm_dead_from_error(e.code, eb), "code": e.code, "err": eb[:300]}
    except Exception as e:
        return {"ok": False, "dead": False, "err": repr(e)[:300]}

def _mark_fcm_dead(uid_, key, h):
    """Неактивный токен (410/UNREGISTERED/INVALID_ARGUMENT): чужой профиль НЕ трогаем (бот не chief, правила не меняем);
    помечаем токен мёртвым у себя — taxi_users/<BOT_UID>/fcmDead/<hash> — и больше на него не шлём."""
    rec = {"uid": uid_, "key": key, "t": int(time.time())}
    ST.setdefault("fcmDead", {})[h] = rec
    bu = bot_uid()
    if bu:
        fb_put(f"taxi_users/{bu}/fcmDead/{h}", rec)
    log(f"push: токен {uid_}/{key} неактивен — помечен мёртвым (fcmDead), из профиля не удаляется")

def send_order_pushes(order_key, o, tokens):
    """Push о новом заказе по tokens [(uid,key,token,hash)]. -> (sent, dead, failed)."""
    if not tokens:
        return 0, 0, 0
    title = "Такси Рождествено"
    body = push_body_for(o)
    data = {"type": "new_order", "orderId": str(order_key), "title": title, "body": body}
    sent = dead = failed = 0
    for uid_, key, tok, h in tokens:
        if h in (ST.get("fcmDead") or {}):
            continue
        r = fcm_send(tok, title, body, data)
        if r.get("ok"):
            sent += 1
        elif r.get("dead"):
            dead += 1
            _mark_fcm_dead(uid_, key, h)
        else:
            failed += 1
            log(f"push {uid_}/{key}: ошибка отправки: {r.get('err')}")
    log(f"Заказ {order_key}: push {sent}/{len(tokens)}" + (f" (неактивных {dead}, ошибок {failed})" if (dead or failed) else ""))
    return sent, dead, failed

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
    with STATE_LOCK:
        _poll_orders_locked()

def _poll_orders_locked():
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
    push_tokens = []
    if new_keys and fcm_enabled():
        push_tokens = collect_push_tokens()
        if not push_tokens:
            push_no_subs_notice()   # v153-fix1 (F2.1): в логах видно, что push не отправляется — подписок нет
    delivered = 0
    wm_blocked = False  # после первого провала в цикле wm не двигаем: недоставленный заказ не должен «сгореть»
    for k, created in new_keys:
        o = orders.get(k)
        text = fmt_order(k, o)
        chats = {u: c for u, c in ST.get("chats", {}).items()
                 if not (isinstance(c, dict) and c.get("muted"))}
        if not chats:
            push_sent = 0
            if push_tokens:
                try:
                    push_sent = send_order_pushes(k, o, push_tokens)[0]
                except Exception as e:
                    log(f"push {k}: ошибка: {e!r}")
            if push_sent > 0:
                delivered += push_sent
                seen.add(k)
                ST["seen"] = sorted(seen)[-SEEN_LIMIT:]
                if not wm_blocked:
                    ST["wm"] = max(wm, created)
                    wm = ST["wm"]
                save_state(ST)
            elif push_tokens and any(t[3] not in (ST.get("fcmDead") or {}) for t in push_tokens):
                # живые push-токены есть, но отправка не удалась (временная ошибка) — повторим на след. цикле
                log(f"Заказ {k}: push не доставлен (временная ошибка) — повтор на следующем цикле")
                wm_blocked = True
            else:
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
        push_sent = 0
        if push_tokens:
            try:
                push_sent = send_order_pushes(k, o, push_tokens)[0]
            except Exception as e:
                log(f"push {k}: ошибка: {e!r}")
        delivered += push_sent
        if sent + push_sent > 0:
            seen.add(k)
            ST["seen"] = sorted(seen)[-SEEN_LIMIT:]
            if not wm_blocked:
                ST["wm"] = max(wm, created)
                wm = ST["wm"]
            save_state(ST)
        else:
            wm_blocked = True
        # если sent+push_sent==0 — заказ НЕ помечаем: попробуем на следующем цикле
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

def handle_update(upd):
    """Обработка одного Update MAX (общая для поллинга /updates и webhook)."""
    if not isinstance(upd, dict):
        return
    with STATE_LOCK:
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
                text = (body.get("text") or "").strip().lower()
            except Exception:
                text = ""
            if mid:
                if mid in _seen_mids:
                    return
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

def poll_updates():
    r = max_updates()
    if not r:
        return
    for upd in (r.get("updates") or []):
        handle_update(upd)
    if r.get("marker") is not None:
        with STATE_LOCK:
            try:
                ST["marker"] = int(r["marker"])
            except Exception:
                ST["marker"] = r["marker"]
            save_state(ST)

# ---------------- HTTP: health + webhook MAX (v153) ----------------
WEBHOOK_Q = queue.Queue()
WEBHOOK_WORKER_STARTED = {"v": False}
STATE_READY = {"v": False}   # True после успешной загрузки состояния из Firebase (до этого webhook-апдейты ждут в очереди)
WEBHOOK_STATS = {"received": 0, "processed": 0, "errors": 0, "bad_secret": 0, "bad_json": 0}

# v153-fix1 (F1): по документации MAX (dev.max.ru/docs-api/methods/POST/subscriptions, поле secret)
# секрет подписки передаётся в заголовке X-Max-Bot-Api-Secret каждого Webhook-запроса.
# Дополнительно (толерантно) принимаем X-Webhook-Secret, query ?secret=/?webhook_secret= и поля тела
# secret/webhook_secret — любое совпадение (hmac.compare_digest) принимается; все несовпавшие — 403 с диагностикой.
WEBHOOK_SECRET_HEADERS = ("X-Max-Bot-Api-Secret", "X-Webhook-Secret")
WEBHOOK_SECRET_QUERY_KEYS = ("secret", "webhook_secret")
WEBHOOK_SECRET_BODY_KEYS = ("secret", "webhook_secret")

def _webhook_hget(headers, name):
    """Значение заголовка без учёта регистра имени (http.client.HTTPMessage или обычный dict)."""
    try:
        v = headers.get(name)
        if v:
            return str(v).strip()
        low = str(name).lower()
        for k in (headers.keys() if headers is not None else []):
            if str(k).lower() == low:
                v = headers.get(k)
                return str(v).strip() if v else ""
    except Exception:
        pass
    return ""

def webhook_secret_ok(got):
    """Секрет обязателен: без WEBHOOK_SECRET или при несовпадении — False (403, событие не обрабатываем).
    Сравнение — hmac.compare_digest по байтам UTF-8 (не падает на не-ASCII значениях заголовка)."""
    if not WEBHOOK_SECRET or not got:
        return False
    try:
        return hmac.compare_digest(str(got).strip().encode("utf-8"), str(WEBHOOK_SECRET).encode("utf-8"))
    except Exception:
        return False

def webhook_path_ok(path):
    p = (path or "").split("?", 1)[0].rstrip("/")
    return p == "/webhook"

def webhook_secret_from_path(path):
    """Альтернатива заголовку: query-параметр ?secret=... (или ?webhook_secret=...) — для ручных проверок/curl."""
    try:
        qs = (path or "").split("?", 1)[1] if "?" in (path or "") else ""
        q = urllib.parse.parse_qs(qs, keep_blank_values=False)
        for k in WEBHOOK_SECRET_QUERY_KEYS:
            v = q.get(k)
            if v:
                return v[0]
        return ""
    except Exception:
        return ""

def webhook_secret_candidates(headers, path, body):
    """Все места, откуда толерантно принимаем секрет: [(источник, значение)] — значения НЕ логируются.
    (а) заголовок X-Max-Bot-Api-Secret (документировано MAX) и X-Webhook-Secret (типовой альтернативный),
    (б) query ?secret= / ?webhook_secret=, (в) поля тела события secret / webhook_secret."""
    res = []
    for hn in WEBHOOK_SECRET_HEADERS:
        v = _webhook_hget(headers, hn)
        if v:
            res.append(("заголовок " + hn, v))
    qv = webhook_secret_from_path(path)
    if qv:
        res.append(("query secret", qv))
    if isinstance(body, dict):
        for bk in WEBHOOK_SECRET_BODY_KEYS:
            bv = body.get(bk)
            if isinstance(bv, str) and bv.strip():
                res.append(("тело " + bk, bv.strip()))
    return res

def webhook_secret_match(headers, path, body):
    """-> (ok, [источники, где секрет вообще передан], источник совпавшего секрета или None).
    Любой совпавший кандидат (hmac.compare_digest) — принимаем; все несовпавшие — 403 с диагностикой."""
    srcs = []
    hit = None
    for src, val in webhook_secret_candidates(headers, path, body):
        srcs.append(src)
        if webhook_secret_ok(val):
            hit = src
    return (hit is not None), srcs, hit

def webhook_diag(headers, path, body=None, raw_present=False, json_ok=False):
    """Безопасная диагностика отклонённого webhook: только ИМЕНА заголовков, query-параметров и верхнеуровневых
    ключей JSON-тела. Значения (секреты, токены, тексты, id) не логируются никогда."""
    try:
        hnames = [str(k)[:60] for k in (headers.keys() if headers is not None else [])][:40]
    except Exception:
        hnames = []
    try:
        qs = (path or "").split("?", 1)[1] if "?" in (path or "") else ""
        qnames = [str(k)[:60] for k in urllib.parse.parse_qs(qs, keep_blank_values=True).keys()][:20]
    except Exception:
        qnames = []
    if isinstance(body, dict):
        bkeys = [str(k)[:60] for k in body.keys()][:40]
    elif raw_present and not json_ok:
        bkeys = ["<не JSON>"]
    elif raw_present and json_ok:
        bkeys = ["<не объект>"]
    else:
        bkeys = []
    return "заголовки: %s, query: %s, тело-ключи: %s" % (hnames, qnames, bkeys)

def _webhook_worker():
    while True:
        upd = WEBHOOK_Q.get()
        while not STATE_READY["v"]:
            time.sleep(0.2)   # состояние из Firebase ещё не загружено — не трогаем ST
        try:
            handle_update(upd)
            WEBHOOK_STATS["processed"] += 1
        except Exception as e:
            WEBHOOK_STATS["errors"] += 1
            log(f"webhook: ошибка обработки: {e!r}")
        finally:
            try:
                WEBHOOK_Q.task_done()
            except Exception:
                pass

def start_webhook_worker():
    if WEBHOOK_WORKER_STARTED["v"]:
        return
    WEBHOOK_WORKER_STARTED["v"] = True
    threading.Thread(target=_webhook_worker, daemon=True).start()

def webhook_enqueue(upd):
    """Кладём Update в очередь webhook-воркера (порядок сохраняется, ответ MAX — сразу 200)."""
    if not WEBHOOK_WORKER_STARTED["v"]:
        start_webhook_worker()
    WEBHOOK_Q.put(upd)

class Health(BaseHTTPRequestHandler):
    def _send(self, code, body=b""):
        try:
            self.send_response(code)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if body:
                self.wfile.write(body)
        except Exception:
            pass
    def do_GET(self):
        self._send(200, b"taxi bridge ok")
    def do_POST(self):
        try:
            if not webhook_path_ok(self.path):
                self._send(404, b"not found")
                return
            WEBHOOK_STATS["received"] += 1
            # v153-fix1: тело читаем ДО проверки секрета — секрет может прийти в query/теле (толерантные источники),
            # а для диагностики 403 нужны имена верхнеуровневых ключей JSON-тела (значения не логируются).
            try:
                n = int(self.headers.get("Content-Length") or "0")
            except Exception:
                n = 0
            raw = None
            len_ok = False
            if 0 < n <= 2 * 1024 * 1024:
                raw = self.rfile.read(n)
                len_ok = True
            upd = None
            parsed_ok = False
            if raw is not None:
                try:
                    parsed = json.loads(raw.decode("utf-8"))
                    parsed_ok = True
                    if isinstance(parsed, dict):
                        upd = parsed
                except Exception:
                    parsed_ok = False
            sec_ok, sec_srcs, sec_hit = webhook_secret_match(self.headers, self.path, upd)
            if not sec_ok:
                WEBHOOK_STATS["bad_secret"] += 1
                if not WEBHOOK_SECRET:
                    why = "WEBHOOK_SECRET не задан в env — /webhook отклоняет запросы"
                elif sec_srcs:
                    why = "секрет не совпал (передан: " + ", ".join(sec_srcs) + ")"
                else:
                    why = "секрет не передан (нет ни в заголовках, ни в query, ни в теле)"
                log("webhook 403: " + why + "; " + webhook_diag(self.headers, self.path, upd, raw is not None, parsed_ok))
                self._send(403, b"forbidden")
                return
            if not len_ok:
                self._send(400, b"bad length")
                return
            if not parsed_ok:
                WEBHOOK_STATS["bad_json"] += 1
                self._send(400, b"bad json")
                return
            if upd is None:
                self._send(400, b"bad update")
                return
            if sec_hit and sec_hit != ("заголовок " + WEBHOOK_SECRET_HEADERS[0]):
                # видно в логах, каким толерантным источником принят секрет (значение не логируется)
                log("webhook: секрет принят (источник: " + sec_hit + ")")
                if sec_hit.startswith("тело "):
                    try:
                        upd.pop(sec_hit[5:], None)   # служебное поле секрета в Update не передаём
                    except Exception:
                        pass
            webhook_enqueue(upd)
            self._send(200, b"ok")
        except Exception as e:
            log(f"webhook: сбой в do_POST: {e!r}")
            self._send(200, b"ok")
    def log_message(self, *a):
        pass

def start_health():
    srv = HTTPServer(("0.0.0.0", PORT), Health)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    log(f"HTTP-сервер (health + POST /webhook) на порту {PORT}")

# ---------------- Лог ----------------
def log(msg):
    print(time.strftime("%H:%M:%S"), msg, flush=True)

# ---------------- Главный цикл ----------------
def main():
    log("=== Мост MAX <-> Firebase запускается ===")
    if MAX_MODE == "webhook":
        ext = (env("RENDER_EXTERNAL_URL", "") or "").rstrip("/")
        log(f"Режим MAX: webhook (поллинг /updates отключён); endpoint: " + ((ext + "/webhook") if ext else "https://<сервис>.onrender.com/webhook"))
    else:
        log("Режим MAX: poll (long polling /updates с marker)" + ("" if WEBHOOK_SECRET else "; WEBHOOK_SECRET не задан — /webhook отвечает 403"))
    if fcm_enabled():
        log("FCM push: включён (FB_SERVICE_ACCOUNT задан)")
    else:
        log("FCM push: выключен (нет FB_SERVICE_ACCOUNT_B64/FB_SERVICE_ACCOUNT в env)")
    start_health()
    start_webhook_worker()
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
    STATE_READY["v"] = True
    t_orders = 0
    while True:
        now = time.time()
        if now - t_orders >= ORDERS_SEC:
            poll_orders()
            t_orders = now
        if MAX_MODE != "webhook":
            poll_updates()   # в webhook-режиме /updates не вызываем (MAX не даёт webhook + long polling вместе)
        time.sleep(1 + random.random())

if __name__ == "__main__":
    main()
