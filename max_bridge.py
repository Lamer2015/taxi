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
     v154 (D5): водителям со статусом paused (снят с линии) или fired (отстранён)
     новые заказы не шлём — ни в MAX, ни push (статус берём из taxi_users).
     v154-fix1 (T1): привязка MAX user_id <-> водитель через deep link
     https://max.ru/<bot>?start=<id> (bot_started.payload или "/start <id>");
     связь хранится в maxSubs[<max_id>]["uid"]; привязанным paused/fired (и ручным
     водителям с drivers/<id>.paused=true) новые заказы в MAX не шлём; без привязки — шлём.
     v154-fix2 (T5): заказ, созданный уже с водителем (drvId), и переназначения существующих заказов —
     личное уведомление ТОЛЬКО назначенному водителю (MAX по привязке чата + FCM push); прежнему —
     «С вас сняли заказ»; остальным — ничего; paused/fired не уведомляем; карта назначений — ST["asg"].
     v156: режим раздачи taxi_rozh/settings/dispatchMode ('all'|'queue'): all — как раньше (всем активным);
     queue — строгая карусель по активным водителям (taxi_users.status='ok') в порядке taxi_rozh/drivers:
     предложение одному водителю (drvId + offer в заказе, копия в drv/<uid>/orders, MAX+push), таймаут
     queueTimeoutSec (деф. 60 с) или отказ (drv/<uid>/rej/<order>) -> следующий; полный круг -> принудительно
     первому отказавшемуся (offer.forced, без «Отклонить»); обратка (backhaulEnabled/backhaulPoints) сильнее
     очереди; гео-приоритет при done (ближайший неразданный заказ по live-треку); состояние очереди —
     taxi_users/<BOT_UID>/queueState (lastDriver/lastIdx/proposals).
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
import json, os, sys, time, random, threading, base64, hashlib, hmac, queue, re, math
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
        st.setdefault("asg", {})
        st.setdefault("qst", {})
        return st
    except Exception:
        return {"marker": 0, "seen": [], "chats": {}, "wm": 0, "bootstrapped": False, "fcmDead": {}, "asg": {}, "qst": {}}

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
    o = {
        "marker": int(st.get("marker") or 0),
        "seen": seen if seen else None,
        "wm": int(st.get("wm") or 0),
        "bootstrapped": bool(st.get("bootstrapped", False)),
    }
    _asg = st.get("asg")   # v154-fix2 (T5): карта назначений (order -> drvId); пишем только если есть
    if isinstance(_asg, dict) and _asg:
        o["asg"] = dict(_asg)
    return o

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
        qs = fb_get(f"taxi_users/{uid}/queueState")   # v156: состояние очереди раздачи
    except FbError as e:
        log(f"load_state_fb: ошибка чтения состояния из Firebase: {e}")
        return False
    dead = dead if isinstance(dead, dict) else {}
    if ms is None and subs is None:
        ST["fcmDead"] = dead
        ST["asg"] = {}
        ST["qst"] = _qstate_norm(qs)   # v156: очередь переживает рестарт
        log(f"В Firebase нет состояния (taxi_users/{uid}) — старт с нуля; локальный кэш: "
            f"marker={ST.get('marker')}, подписчиков={len(ST.get('chats', {}))}")
        return True
    st = {"marker": 0, "seen": [], "chats": {}, "wm": 0, "bootstrapped": False, "fcmDead": dead, "asg": {}, "qst": _qstate_norm(qs)}
    if isinstance(ms, dict):
        st["marker"] = int(ms.get("marker") or 0)
        st["seen"] = list(ms.get("seen") or [])[:SEEN_LIMIT]
        st["wm"] = int(ms.get("wm") or 0)
        st["bootstrapped"] = bool(ms.get("bootstrapped"))
        if isinstance(ms.get("asg"), dict):
            st["asg"] = dict(ms.get("asg"))   # v154-fix2 (T5): карта назначений переживает рестарт
    if isinstance(subs, dict):
        for k, v in subs.items():
            if isinstance(v, dict):
                _rec = {"t": int(v.get("t") or 0), "muted": 1 if v.get("muted") else 0}
                if v.get("uid"):
                    _rec["uid"] = str(v.get("uid"))   # v154-fix1 (T1): привязка MAX user_id -> водитель
                st["chats"][str(k)] = _rec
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

# v154 (D5): статусы taxi_users, которым не шлём новые заказы (MAX и push)
DRV_SKIP_STATUS = ("paused", "fired")
_UNSET = object()

def _drv_status_of(u):
    """Статус профиля taxi_users в нижнем регистре ('' — не задан)."""
    if not isinstance(u, dict):
        return ""
    return str(u.get("status") or "").strip().lower()

def drv_status_skip(taxi_users):
    """v154 (D5): карты пропуска рассылки новых заказов -> (by_uid, by_max).
    by_uid: ключ taxi_users (Firebase uid) -> статус;
    by_max: значения полей профиля maxId / maxChatId / maxUserId -> статус (если привязка MAX-аккаунта задана в профиле)."""
    by_uid, by_max = {}, {}
    if not isinstance(taxi_users, dict):
        return by_uid, by_max
    for k, u in taxi_users.items():
        st = _drv_status_of(u)
        if not st:
            continue
        by_uid[str(k)] = st
        for f in ("maxId", "maxChatId", "maxUserId"):
            v = u.get(f)
            if v not in (None, ""):
                by_max[str(v)] = st
    return by_uid, by_max

def drv_chat_skipped(chat_key, by_uid, by_max):
    """True, если получатель MAX (ключ maxSubs) в taxi_users помечен paused/fired."""
    st = by_uid.get(str(chat_key)) or by_max.get(str(chat_key))
    return st in DRV_SKIP_STATUS

# ---------------- v154-fix1 (T1): привязка MAX user_id <-> водитель ----------------
def _drv_paused_map(raw_drivers):
    """v154-fix1 (T1): id -> paused(bool) из taxi_rozh/drivers (per-order v2 объект или legacy массив)."""
    res = {}
    items = []
    if isinstance(raw_drivers, list):
        items = raw_drivers
    elif isinstance(raw_drivers, dict):
        items = [v for k, v in raw_drivers.items() if not str(k).startswith("_") and isinstance(v, dict)]
    for d in items:
        if not isinstance(d, dict):
            continue
        did = d.get("id")
        if did in (None, ""):
            continue
        res[str(did)] = bool(d.get("paused"))
    return res

def max_link_skip(chats, chat_key, taxi_users, drv_paused):
    """v154-fix1 (T1): привязан ли MAX-чат к водителю (chats[chat_key]["uid"]) и надо ли его пропустить.
    -> (skip: bool, reason: str). Нет привязки -> (False, "") — fail-open, заказ уходит (как в push).
    target в taxi_users: paused/fired -> skip, иначе шлём.
    target не в taxi_users (ручной водитель): drv_paused[target] True -> skip, False -> шлём;
    target отсутствует и в drivers (профиль удалён) -> skip; если drivers не прочитан (drv_paused None) -> шлём (fail-open)."""
    rec = chats.get(chat_key) if isinstance(chats, dict) else None
    target = str(rec.get("uid") or "").strip() if isinstance(rec, dict) else ""
    if not target:
        return False, ""
    tu = taxi_users if isinstance(taxi_users, dict) else {}
    if target in tu:
        stt = _drv_status_of(tu.get(target))
        if stt in DRV_SKIP_STATUS:
            return True, stt
        return False, stt or "ok"
    if isinstance(drv_paused, dict):
        if target in drv_paused:
            return (True, "paused") if drv_paused.get(target) else (False, "ok")
        return True, "deleted"
    return False, "no-drivers"

def _bind_max_link(payload):
    """v154-fix1 (T1): проверить payload диплинка (?start=<id>): это существующий водитель?
    Принимаем ключ taxi_users (auth-водитель) или id из taxi_rozh/drivers (в т.ч. ручной водитель).
    -> id цели привязки или "" (не распознан)."""
    p = str(payload or "").strip()
    if not (4 <= len(p) <= 64) or any(not (ch.isalnum() or ch in "_-") for ch in p):
        return ""
    try:
        tu = fb_get("taxi_users")
        if isinstance(tu, dict) and p in tu:
            return p
    except FbError as e:
        log(f"привязка MAX: taxi_users не прочитан: {e}")
    try:
        dm = _drv_paused_map(fb_get("taxi_rozh/drivers"))
        if p in dm:
            return p
    except FbError as e:
        log(f"привязка MAX: drivers не прочитан: {e}")
    return ""

def collect_push_tokens(users=_UNSET):
    """Токены из taxi_users/<uid>/fcmTokens (ключ -> {token,t,ua}): [(uid,key,token,hash)] без мёртвых и дублей.
    users — уже прочитанный taxi_users (если не передан — читаем здесь). v154 (D5): paused/fired пропускаем."""
    if users is _UNSET:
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
        if _drv_status_of(u) in DRV_SKIP_STATUS:
            continue   # v154 (D5): снятым с линии / отстранённым push не шлём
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

# ---------------- v154-fix2 (T5): личные уведомления о назначении заказа (только назначенному водителю) ----------------
def assign_body_for(o):
    """«Вам назначен заказ: <откуда> → <куда>, <цена> ₽» + комментарий (если есть)."""
    if not isinstance(o, dict):
        return "Вам назначен заказ"
    a = o.get("addr") or o.get("from") or o.get("ot") or ""
    b = o.get("to") or o.get("dst") or ""
    price = o.get("price") or o.get("p") or o.get("cost") or ""
    route = (str(a) + " → " + str(b)) if (a or b) else "—"
    s = "Вам назначен заказ: " + route
    if price != "":
        s += f", {price} ₽"
    comment = str(o.get("comment") or "").strip()
    if comment:
        s += f" · Комментарий: {comment[:200]}"
    return s

def unassign_body_for(o):
    """«С вас сняли заказ: <откуда> → <куда>»."""
    if not isinstance(o, dict):
        return "С вас сняли заказ"
    a = o.get("addr") or o.get("from") or o.get("ot") or ""
    b = o.get("to") or o.get("dst") or ""
    route = (str(a) + " → " + str(b)) if (a or b) else "—"
    return "С вас сняли заказ: " + route

def send_driver_notice(target, text, typ, order_key, tokens=None):
    """v154-fix2 (T5): личное уведомление ТОЛЬКО водителю target (Firebase uid или id ручного водителя):
    MAX — во все привязанные к нему чаты (chats[chat]["uid"] == target, не muted); FCM push — по его токенам.
    Другим водителям о чужом назначении — ничего. -> (sent, failed).
    sent — сколько каналов доставлено (MAX-чаты + push-токены); failed — временные ошибки доставки."""
    t = str(target)
    chats = ST.get("chats") or {}
    max_sent = 0
    failed = 0
    for chat_id, c in chats.items():
        if not isinstance(c, dict) or c.get("muted"):
            continue
        if str(c.get("uid") or "") != t:
            continue
        ok_sent = False
        for attempt in range(SEND_RETRY):
            r = max_send(chat_id, text)
            if isinstance(r, dict):
                ok_sent = True
                break
            if attempt + 1 < SEND_RETRY:
                time.sleep(SEND_PAUSE)
        if ok_sent:
            max_sent += 1
        else:
            failed += 1
        time.sleep(SEND_PAUSE)  # лимит MAX: 2 сообщения/сек в диалог
    push_sent = 0
    title = "Такси Рождествено"
    data = {"type": str(typ), "orderId": str(order_key), "title": title, "body": text}
    toks = [x for x in (tokens or []) if str(x[0]) == t and x[3] not in (ST.get("fcmDead") or {})]
    for _uid, _key, tok, h in toks:
        if h in (ST.get("fcmDead") or {}):
            continue
        r = fcm_send(tok, title, text, data)
        if r.get("ok"):
            push_sent += 1
        elif r.get("dead"):
            _mark_fcm_dead(_uid, _key, h)
        else:
            failed += 1
            log(f"push {_uid}/{_key}: ошибка отправки: {r.get('err')}")
    sent = max_sent + push_sent
    log(f"Заказ {order_key}: уведомление водителю {t} ({typ}) — доставлено {sent} (MAX {max_sent}, push {push_sent})" + (f", ошибок {failed}" if failed else ""))
    return sent, failed

# ---------------- v156: режим раздачи заказов (all | queue), очередь-карусель, обратка, гео-приоритет ----------------
Q_MODE_DEFAULT = "all"
Q_TIMEOUT_DEFAULT = 60
Q_TIMEOUT_MIN = 5
Q_TIMEOUT_MAX = 600
Q_POS_MAX_AGE_MS = 15 * 60 * 1000   # позиция водителя из live-трека считается актуальной 15 минут
# Список обратки по умолчанию (ключи точек — как в ROUTES_RAW/geo_points; сравнение нестрогое: префикс/слово/ё→е).
# В RTDB: taxi_rozh/settings/backhaulPoints (массив) — Павел может добавлять/убирать без деплоя.
# Кирпичная в список не входит и дополнительно игнорируется, даже если её туда добавить («туда не ездим»).
Q_DEFAULT_BACKHAUL_POINTS = ["выполз", "новинки", "подгоры", "шелехм", "гаврил", "поляна", "торновое", "усинк",
                             "спирт", "парников", "западн", "вторая проходная", "сосновая", "зеленая", "строителей"]
# v156-fix1: группы направлений обратки (taxi_rozh/settings/backhaulGroups — массив массивов названий точек).
# Обе точки («Куда» активного заказа и «Откуда» нового) в списке обратки и в ОДНОЙ группе -> обратка (вне очереди).
# Пусто/нет -> эти две группы: ЗАПАД (шелехм, новинки, торновое) и ВОСТОК (гаврил, подгоры, выполз).
# ВНИМАНИЕ (v156-fix3, просьба Павла): в дефолтах — «торновое» через «о» (не «тарновое»/«Тёрновое»).
# Кирпичная вырезается; группы — пересечение с backhaulPoints (точка не из списка обратки группой не считается).
Q_DEFAULT_BACKHAUL_GROUPS = [["шелехм", "новинки", "торновое"], ["гаврил", "подгоры", "выполз"]]
Q_BUILTIN_GEO = {"гаврил": [53.36541, 50.12231], "гаврил ост": [53.36541, 50.12231], "колония": [53.25677, 50.02125],
                 "маг": [53.31213, 50.11063], "магаз": [53.31213, 50.11063], "новинки": [53.24756, 49.91103],
                 "подгоры": [53.31666, 50.11057], "подгоры источник": [53.3199, 50.11466], "усинк": [53.25708, 50.08484],
                 "тарновое": [53.27634, 49.94801], "выполз": [53.29433, 50.11878], "шелехм": [53.24403, 49.86444],
                 "шелехм лес": [53.246, 49.86], "конюшня": [53.24846, 50.07723], "юбилейн": [53.24846, 50.07723]}


def _q_get(path):
    """Безопасное чтение (FbError -> None): настройки/треки/geo/drv не должны ронять цикл очереди."""
    try:
        return fb_get(path)
    except FbError as e:
        log(f"fb_get {path}: {e}")
        return None


def _q_now_ms():
    return int(time.time() * 1000)


def _q_norm(s):
    s = str(s or "").lower().replace("ё", "е")
    s = re.sub(r"[.$#\[\]]", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    s = re.sub(r"\b1\s+я\b", "первая", s)
    s = re.sub(r"\b2\s+я\b", "вторая", s)
    s = re.sub(r"\b3\s+я\b", "третья", s)
    return s


def _q_lev(a, b):
    if a == b:
        return 0
    if not a:
        return len(b)
    if not b:
        return len(a)
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (0 if ca == cb else 1)))
        prev = cur
    return prev[-1]


def _q_dist_m(a, b):
    """Расстояние по гаверсинусу, метры."""
    try:
        r = 6371000.0
        dlat = (b[0] - a[0]) * math.pi / 180.0
        dlon = (b[1] - a[1]) * math.pi / 180.0
        x = (math.sin(dlat / 2) ** 2 + math.cos(a[0] * math.pi / 180.0) *
             math.cos(b[0] * math.pi / 180.0) * math.sin(dlon / 2) ** 2)
        return 2 * r * math.asin(min(1.0, math.sqrt(x)))
    except Exception:
        return 1e12


def _q_coords(c):
    try:
        if isinstance(c, dict):
            c = c.get("c")
        if not isinstance(c, (list, tuple)) or len(c) < 2:
            return None
        la, lo = float(c[0]), float(c[1])
        if not (-90.0 <= la <= 90.0 and -180.0 <= lo <= 180.0):
            return None
        return (round(la, 5), round(lo, 5))
    except Exception:
        return None


def _q_geo_prep(geo_raw):
    """Индекс geo-точек taxi_rozh/geo (+ встроенные точки index.html): norm-имя -> {'key', 'coords'}.
    -> (idx, keys_sorted)"""
    idx = {}

    def _add(name, key, coords):
        n = _q_norm(name)
        if n and n not in idx and coords:
            idx[n] = {"key": str(key), "coords": coords}

    if isinstance(geo_raw, dict):
        for k, v in geo_raw.items():
            ks = str(k or "")
            if not ks or ks.startswith("__") or not v:
                continue
            if isinstance(v, dict) and v.get("del"):
                continue
            coords = _q_coords(v)
            if not coords:
                continue
            _add(ks, ks, coords)
            if isinstance(v, dict):
                for a in (v.get("al") or []):
                    _add(a, ks, coords)
                if v.get("name"):
                    _add(v.get("name"), ks, coords)
    for k, c in Q_BUILTIN_GEO.items():
        _add(k, k, _q_coords(c))
    return idx, sorted(idx.keys(), key=len, reverse=True)


def _q_geo_resolve(name, gidx, gkeys):
    """Гео-точка по названию (как findPt в index.html: точное, вхождение, Левенштейн). -> dict|None"""
    n = _q_norm(name)
    if not n:
        return None
    hit = gidx.get(n)
    if hit is None:
        for k in gkeys:
            if k and k in n:
                hit = gidx[k]
                break
        if hit is None:
            for k in gkeys:
                if len(n) >= 4 and k and n in k:
                    hit = gidx[k]
                    break
        if hit is None:
            for k in gkeys:
                if len(n) >= 4 and len(k) >= 4 and _q_lev(n, k) <= 2:
                    hit = gidx[k]
                    break
        if hit is None:
            for k in gkeys:
                if _q_lev(n, k) <= 1:
                    hit = gidx[k]
                    break
    if hit and hit.get("coords"):
        c = hit["coords"]
        return {"id": "c:%.5f,%.5f" % (c[0], c[1]), "key": hit.get("key"), "coords": c, "norm": n}
    if hit and hit.get("key"):
        return {"id": "k:" + str(hit["key"]), "key": hit["key"], "coords": None, "norm": n}
    return {"id": "t:" + n, "key": None, "coords": None, "norm": n}


def _q_same_point(a_raw, b_raw, gidx, gkeys):
    """ТОЧНОЕ совпадение geo-точки (без радиуса): одинаковые координаты/ключ/нормализованное имя."""
    ra = _q_geo_resolve(a_raw, gidx, gkeys)
    rb = _q_geo_resolve(b_raw, gidx, gkeys)
    if not ra or not rb:
        return False
    if ra["coords"] and rb["coords"]:
        return ra["coords"] == rb["coords"]
    if ra["key"] and rb["key"]:
        return ra["key"] == rb["key"]
    return ra["norm"] == rb["norm"]


def _q_point_coords(raw, gidx, gkeys):
    r = _q_geo_resolve(raw, gidx, gkeys)
    return r["coords"] if (r and r.get("coords")) else None


def _q_name_compat(a, b):
    """Совместимость названий точек: равно / одно является префиксом другого (от 4 символов) / вхождение словом."""
    if not a or not b:
        return False
    if a == b:
        return True
    if len(a) >= 4 and len(b) >= 4 and (a.startswith(b) or b.startswith(a)):
        return True
    wa, wb = " " + a + " ", " " + b + " "
    if len(a) >= 4 and wa in wb:
        return True
    if len(b) >= 4 and wb in wa:
        return True
    return False


def _q_bh_points(settings):
    raw = settings.get("backhaulPoints") if isinstance(settings, dict) else None
    pts = []
    if isinstance(raw, list):
        pts = [str(x).strip() for x in raw if isinstance(x, str) and str(x).strip()]
    elif isinstance(raw, dict):
        pts = [str(v).strip() for k, v in raw.items()
               if not str(k).startswith("_") and isinstance(v, str) and str(v).strip()]
    if not pts:
        pts = list(Q_DEFAULT_BACKHAUL_POINTS)
    return [p for p in pts if "кирпич" not in _q_norm(p)]


def _q_bh_groups(settings):
    """v156-fix1: группы направлений обратки из taxi_rozh/settings/backhaulGroups (массив массивов названий точек).
    Пусто/нет/мусор -> Q_DEFAULT_BACKHAUL_GROUPS. Кирпичная вырезается (группа может стать пустой -> отбрасывается)."""
    raw = settings.get("backhaulGroups") if isinstance(settings, dict) else None
    groups = []

    def _grp(g):
        out = []
        if isinstance(g, list):
            out = [str(x).strip() for x in g if isinstance(x, str) and str(x).strip()]
        elif isinstance(g, dict):
            out = [str(v).strip() for k, v in g.items()
                   if not str(k).startswith("_") and isinstance(v, str) and str(v).strip()]
        return [x for x in out if "кирпич" not in _q_norm(x)]

    if isinstance(raw, list):
        for g in raw:
            gg = _grp(g)
            if gg:
                groups.append(gg)
    elif isinstance(raw, dict):
        def _ord(k):
            ks = str(k)
            return (0, int(ks), "") if ks.isdigit() else (1, 0, ks)
        for k in sorted(raw.keys(), key=_ord):
            if str(k).startswith("_"):
                continue
            gg = _grp(raw.get(k))
            if gg:
                groups.append(gg)
    if not groups:
        groups = [list(g) for g in Q_DEFAULT_BACKHAUL_GROUPS]
    return groups


def queue_settings(raw):
    """Настройки раздачи из taxi_rozh/settings: mode ('all'|'queue'), timeout (сек, 5..600, деф. 60),
    backhaulOn (деф. True), backhaulPoints (деф. Q_DEFAULT_BACKHAUL_POINTS), backhaulGroups (деф. Q_DEFAULT_BACKHAUL_GROUPS)."""
    s = raw if isinstance(raw, dict) else {}
    mode = str(s.get("dispatchMode") or "").strip().lower()
    if mode != "queue":
        mode = "all"
    to = s.get("queueTimeoutSec")
    try:
        to = int(float(to))
    except Exception:
        to = Q_TIMEOUT_DEFAULT
    if to < Q_TIMEOUT_MIN or to > Q_TIMEOUT_MAX:
        to = Q_TIMEOUT_DEFAULT
    bh = s.get("backhaulEnabled", True)
    bh_on = not (bh is False or bh == 0 or (isinstance(bh, str) and bh.strip().lower() in ("false", "0", "off", "no")))
    return {"mode": mode, "timeout": to, "backhaulOn": bh_on, "backhaulPoints": _q_bh_points(s),
            "backhaulGroups": _q_bh_groups(s)}


# v156-fix2 (D2): диагностика раздачи в логах Render — раз в 60 с строка
# «Раздача: dispatchMode=<all|queue|?> (settings читаются: ok|отклонено) …» (видно, читаются ли настройки и какой режим видит мост).
_dispatch_log = {"t": None}


def log_dispatch_status(force=False):
    now = time.time()
    last = _dispatch_log.get("t")
    if not force and last is not None and (now - last) < 60:
        return None
    _dispatch_log["t"] = now
    try:
        raw = fb_get("taxi_rozh/settings")
    except FbError as e:
        log("Раздача: dispatchMode=? (settings читаются: отклонено) · " + str(e)[:160])
        return None
    s = raw if isinstance(raw, dict) else {}
    cfg = queue_settings(s)
    cnt = _q_shift_counts()
    sh = (f"на линии {cnt[0]} из {cnt[1]}" if cnt is not None else "на линии ? из ?")
    extra = (f"{sh} · таймаут {cfg['timeout']} с · обратка {'вкл' if cfg['backhaulOn'] else 'выкл'}"
             f" · точек {len(cfg['backhaulPoints'])} · групп {len(cfg['backhaulGroups'])}")
    if isinstance(raw, dict) and "dispatchMode" in raw:
        mr = str(raw.get("dispatchMode") or "").strip().lower()
        if mr not in ("all", "queue"):
            extra += f" · dispatchMode в базе={raw.get('dispatchMode')!r} (неизвестно -> all)"
    log(f"Раздача: dispatchMode={cfg['mode']} (settings читаются: ok) · {extra}")
    return cfg


def _qstate_norm(qs):
    q = {"lastDriver": "", "lastIdx": -1, "proposals": {}, "updatedAt": 0}
    if isinstance(qs, dict):
        q["lastDriver"] = str(qs.get("lastDriver") or "")
        try:
            q["lastIdx"] = int(qs.get("lastIdx", -1))
        except Exception:
            q["lastIdx"] = -1
        pr = qs.get("proposals")
        if isinstance(pr, dict):
            for k, p in pr.items():
                if isinstance(p, dict) and p.get("uid"):
                    q["proposals"][str(k)] = dict(p)
        try:
            q["updatedAt"] = int(qs.get("updatedAt") or 0)
        except Exception:
            q["updatedAt"] = 0
    return q


def qstate():
    """Текущее состояние очереди (ST['qst']): lastDriver/lastIdx (указатель карусели) + proposals {orderKey: {...}}."""
    q = _qstate_norm(ST.get("qst"))
    ST["qst"] = q
    return q


def save_qstate():
    """v156: queueState в Firebase taxi_users/<BOT_UID>/queueState (переживает рестарт) + локальный кэш."""
    q = ST.get("qst")
    if not isinstance(q, dict):
        return False
    q["updatedAt"] = _q_now_ms()
    uid_ = None
    try:
        uid_ = bot_uid()
    except Exception:
        pass
    ok = False
    if uid_:
        ok = fb_put(f"taxi_users/{uid_}/queueState", q)
    if not ok:
        save_state_local(ST)
    return ok


def _q_drivers_list(drivers_raw):
    if isinstance(drivers_raw, list):
        return [d for d in drivers_raw if isinstance(d, dict)]
    if isinstance(drivers_raw, dict):
        return [v for k, v in drivers_raw.items() if not str(k).startswith("_") and isinstance(v, dict)]
    return []


def _q_drv_has_me(drv_raw):
    """v156-fix5: есть ли в taxi_rozh/drv записи me (профили водителей). Если нет — узел не прочитан/старый формат
    (в тестах-моках fb_get может вернуть что угодно) -> onShift неизвестен, работаем как раньше (fail-open/фолбэк)."""
    if not isinstance(drv_raw, dict):
        return False
    for k, v in drv_raw.items():
        if str(k).startswith("_"):
            continue
        if isinstance(v, dict) and isinstance(v.get("me"), dict):
            return True
    return False


def _q_onshift(drv_raw, uid):
    """v156-fix5 (P1): водитель на линии — taxi_rozh/drv/<uid>/me/onShift === true (истинное булево True)."""
    if not isinstance(drv_raw, dict) or uid in (None, ""):
        return False
    ent = drv_raw.get(str(uid))
    if not isinstance(ent, dict):
        return False
    me = ent.get("me")
    return isinstance(me, dict) and me.get("onShift") is True


def _q_members(taxi_users, drivers_raw, drv_raw=None, only_shift=True):
    """v156: состав очереди — водители со статусом taxi_users 'ok' (не paused/fired), в порядке списка водителей
    taxi_rozh/drivers; ручные (без uid) не участвуют. v156-fix5 (P1): только те, кто НА ЛИНИИ —
    taxi_rozh/drv/<uid>/me/onShift === true (drv_raw — прочитанный taxi_rozh/drv; если drv_raw не передан,
    фолбэк по полю onShift из taxi_rozh/drivers — для юнитов/совместимости)."""
    if not isinstance(taxi_users, dict) or drivers_raw is None:
        return []
    out = []
    for d in _q_drivers_list(drivers_raw):
        did = d.get("id")
        if did in (None, ""):
            continue
        did = str(did)
        uidv = d.get("uid")
        if not uidv:
            continue
        if d.get("paused"):
            continue
        prof = taxi_users.get(str(uidv)) or taxi_users.get(did)
        if _drv_status_of(prof) != "ok":
            continue
        if only_shift:
            if drv_raw is None:
                # фолбэк без drv/<uid>/me/onShift (юниты/legacy): явный onShift=false исключает, отсутствие поля — не исключает
                if d.get("onShift") is False or d.get("onShift") == 0:
                    continue
            elif not _q_onshift(drv_raw, uidv):
                continue
        if did not in out:
            out.append(did)
    return out


def _q_ok_user_count(taxi_users):
    """v156-fix5 (P4/P5): сколько ok-водителей в taxi_users (для лога «всего ok: N» в all-режиме)."""
    if not isinstance(taxi_users, dict):
        return 0
    n = 0
    for k, u in taxi_users.items():
        if not isinstance(u, dict):
            continue
        if str(u.get("role") or "") not in ("", "drv"):
            continue
        if _drv_status_of(u) == "ok":
            n += 1
    return n


def _q_onshift_ok_count(taxi_users, drv_raw):
    """v156-fix5 (P7): сколько ok-водителей на линии (drv/<uid>/me/onShift === true)."""
    if not isinstance(taxi_users, dict) or not isinstance(drv_raw, dict):
        return 0
    n = 0
    for k, u in taxi_users.items():
        if not isinstance(u, dict):
            continue
        if str(u.get("role") or "") not in ("", "drv"):
            continue
        if _drv_status_of(u) == "ok" and _q_onshift(drv_raw, k):
            n += 1
    return n


def _q_chat_onshift(chats, chat_key, drv_raw):
    """v156-fix5 (P7): можно ли слать предложение в MAX-чат по onShift. drv_raw не прочитан (None) — fail-open
    (как раньше); чат без привязки uid — fail-open; привязанный — только если drv/<uid>/me/onShift === true."""
    if not _q_drv_has_me(drv_raw):
        return True
    rec = chats.get(chat_key) if isinstance(chats, dict) else None
    target = str(rec.get("uid") or "").strip() if isinstance(rec, dict) else ""
    if not target:
        return True
    return _q_onshift(drv_raw, target)


def _q_filter_push_tokens(tokens, drv_raw):
    """v156-fix5 (P7): push-токены только водителям на линии (если drv прочитан; None — fail-open как раньше)."""
    if not _q_drv_has_me(drv_raw):
        return list(tokens or [])
    return [t for t in (tokens or []) if _q_onshift(drv_raw, t[0])]


def _q_shift_counts():
    """v156-fix5 (P5): (на линии M, всего ok N) для строки лога «Раздача: …»; None при ошибке чтения."""
    try:
        tu = fb_get("taxi_users")
        dr = fb_get("taxi_rozh/drivers")
        drv = fb_get("taxi_rozh/drv")
    except FbError:
        return None
    drv = drv if _q_drv_has_me(drv) else None
    ok = _q_members(tu, dr, drv, only_shift=False)
    on = _q_members(tu, dr, drv, only_shift=True)
    return (len(on), len(ok))


def _q_next_by_circle(q, members, rejected=None):
    """Следующий по кругу после указателя очереди (lastDriver/lastIdx), кроме rejected. -> (driver|None, idx|None)"""
    n = len(members)
    if n == 0:
        return None, None
    ld = str(q.get("lastDriver") or "")
    rej = set(str(x) for x in (rejected or []))
    if ld and ld in members:
        first_i = (members.index(ld) + 1) % n
    else:
        # последний назначенный выбыл (paused/fired/удалён) или назначений ещё не было:
        # продолжаем с того же номера по кругу (lastIdx % n), при lastIdx<0 — с первого
        try:
            li = int(q.get("lastIdx", -1))
        except Exception:
            li = -1
        first_i = 0 if li < 0 else (li % n)
    for step in range(n):
        i = (first_i + step) % n
        if members[i] in rej:
            continue
        return members[i], i
    return None, None


def _q_route_fields(o):
    a = o.get("addr") or o.get("from") or o.get("ot") or ""
    b = o.get("to") or o.get("dst") or ""
    price = o.get("price")
    if price in (None, ""):
        price = o.get("p") if o.get("p") not in (None, "") else o.get("cost")
    if price is None:
        price = ""
    return str(a), str(b), price


def offer_body_for(o, timeout_sec=60, kind=""):
    """MAX/push текст предложения заказа (очередь/обратка/гео-приоритет)."""
    a, b, price = _q_route_fields(o if isinstance(o, dict) else {})
    lines = ["🚕 заказ предложен тебе"]
    if a:
        lines.append(f"Откуда: {a}")
    if b:
        lines.append(f"Куда: {b}")
    if price != "":
        lines.append(f"Цена: {price} ₽")
    c = str((o or {}).get("comment") or "").strip() if isinstance(o, dict) else ""
    if c:
        lines.append(f"Комментарий: {c[:200]}")
    if kind == "backhaul":
        lines.append("↩ заказ на месте высадки (обратка)")
    lines.append(f"⏳ Прими или отклони в приложении в течение {int(timeout_sec)} сек.")
    return "\n".join(lines)


def forced_body_for(o):
    """MAX/push текст принудительного назначения после полного круга."""
    a, b, price = _q_route_fields(o if isinstance(o, dict) else {})
    s = f"🚕 заказ назначен принудительно, ты следующий: {a} → {b}"
    if price != "":
        s += f", {price} ₽"
    c = str((o or {}).get("comment") or "").strip() if isinstance(o, dict) else ""
    if c:
        s += f" · Комментарий: {c[:200]}"
    return s + "\nОтклонить нельзя — прими заказ в приложении."


def _q_in_bh(raw, bh_pts, gidx, gkeys):
    """v156-fix1: точка входит в СПИСОК ОБРАТКИ (backhaulPoints) — имя (ё→е/префикс/слово) или та же geo-точка
    (совпадение координат). Кирпичная игнорируется всегда. -> имя точки списка | None"""
    n = _q_norm(raw)
    if not n or "кирпич" in n:
        return None
    r = _q_geo_resolve(raw, gidx, gkeys)
    for bp in (bh_pts or []):
        nb = _q_norm(bp)
        if not nb or "кирпич" in nb:
            continue
        if _q_name_compat(n, nb):
            return bp
        rb = _q_geo_resolve(bp, gidx, gkeys)
        if r and rb and r.get("coords") and rb.get("coords") and r["coords"] == rb["coords"]:
            return bp
    return None


def _q_pt_in_group(raw, group, gidx, gkeys):
    """v156-fix1: точка raw совпадает с одной из точек группы направлений (имя или та же geo-точка)."""
    n = _q_norm(raw)
    if not n or "кирпич" in n:
        return False
    r = _q_geo_resolve(raw, gidx, gkeys)
    for gp in (group or []):
        ng = _q_norm(gp)
        if not ng or "кирпич" in ng:
            continue
        if _q_name_compat(n, ng):
            return True
        rg = _q_geo_resolve(gp, gidx, gkeys)
        if r and rg and r.get("coords") and rg.get("coords") and r["coords"] == rg["coords"]:
            return True
    return False


def _q_same_bh_group(a_raw, b_raw, bh_groups, gidx, gkeys):
    """v156-fix1: точки a_raw и b_raw принадлежат ОДНОЙ И ТОЙ ЖЕ группе направлений (backhaulGroups)."""
    if not bh_groups or not isinstance(bh_groups, (list, tuple)):
        return False
    ga = gb = None
    for i, grp in enumerate(bh_groups):
        if ga is None and _q_pt_in_group(a_raw, grp, gidx, gkeys):
            ga = i
        if gb is None and _q_pt_in_group(b_raw, grp, gidx, gkeys):
            gb = i
        if ga is not None and gb is not None:
            break
    return ga is not None and gb is not None and ga == gb


def _q_find_backhaul(new_o, orders, keys, members, bh_pts, geo_pair, bh_groups=None):
    """v156 (Q8) + v156-fix1 (группы направлений): «заказ на месте высадки (обратка)» — водитель с активным (acc/way)
    заказом, у которого «Куда» входит в СПИСОК ОБРАТКИ (backhaulPoints) и:
      (а) «Откуда» нового заказа — ТА ЖЕ geo-точка (точное совпадение, без радиуса), ИЛИ
      (б) «Откуда» нового заказа тоже в списке обратки и обе точки в ОДНОЙ группе направлений (backhaulGroups).
    Если «Куда» активного не в списке обратки — обратки нет; обе в списке, но в разных группах — обратки нет.
    Кирпичная игнорируется всегда. -> driver_id | ''"""
    if not isinstance(new_o, dict) or not bh_pts:
        return ""
    from_raw = new_o.get("from") or new_o.get("addr") or new_o.get("ot") or ""
    nf = _q_norm(from_raw)
    if not nf or "кирпич" in nf:
        return ""
    gidx, gkeys = geo_pair
    from_in = _q_in_bh(from_raw, bh_pts, gidx, gkeys)
    for d_ in members:
        for k2 in keys:
            ao = orders.get(k2)
            if not isinstance(ao, dict):
                continue
            if str(ao.get("status") or "") not in ("acc", "way"):
                continue
            dd = ao.get("drvId")
            if dd in (None, "") or str(dd) != d_:
                continue
            to_raw = ao.get("to") or ao.get("dst") or ""
            if not _q_in_bh(to_raw, bh_pts, gidx, gkeys):
                continue   # «Куда» активного не в списке обратки -> обратки нет (прежнее поведение)
            if _q_same_point(to_raw, from_raw, gidx, gkeys):
                return d_    # (а) та же geo-точка (как раньше)
            if from_in and _q_same_bh_group(to_raw, from_raw, bh_groups or [], gidx, gkeys):
                return d_    # (б) обе точки в списке обратки и в одной группе направлений
    return ""


def _q_broadcast_free(k, o, exclude_uid, push_tokens, tu, drv_by_uid, drv_by_max, drv_paused, drv_all=None):
    """v156 (all) + v156-fix5 (P7): разослать освободившийся заказ всем активным НА ЛИНИИ, кроме отказавшегося. -> delivered"""
    chats_all = ST.get("chats") or {}
    chats = {u: c for u, c in chats_all.items() if not (isinstance(c, dict) and c.get("muted"))}
    kept = {}
    for u_, c_ in chats.items():
        if str(u_) == str(exclude_uid) or str((c_ or {}).get("uid") or "") == str(exclude_uid):
            continue
        if drv_chat_skipped(u_, drv_by_uid, drv_by_max):
            continue
        sk, _why = max_link_skip(chats_all, u_, tu, drv_paused)
        if sk:
            continue
        if not _q_chat_onshift(chats_all, u_, drv_all):
            continue
        kept[u_] = c_
    sent = 0
    text = fmt_order(k, o)
    for u_ in kept:
        ok_sent = False
        for attempt in range(SEND_RETRY):
            r = max_send(u_, text)
            if isinstance(r, dict):
                ok_sent = True
                break
            if attempt + 1 < SEND_RETRY:
                time.sleep(SEND_PAUSE)
        if ok_sent:
            sent += 1
        time.sleep(SEND_PAUSE)
    push_sent = 0
    toks = [x for x in (push_tokens or []) if str(x[0]) != str(exclude_uid)]
    toks = _q_filter_push_tokens(toks, drv_all)
    if toks:
        try:
            push_sent = send_order_pushes(k, o, toks)[0]
        except Exception as e:
            log(f"push {k}: ошибка: {e!r}")
    if sent + push_sent == 0 and _q_drv_has_me(drv_all) and _q_onshift_ok_count(tu, drv_all) == 0:
        log(f"Раздача: на линии никого — заказ {k} ждёт (всего ok: {_q_ok_user_count(tu)})")
        return 0
    log(f"Заказ {k}: после отказа {exclude_uid} разослан заново: MAX {sent}/{len(kept)}, push {push_sent}")
    return sent + push_sent


def _queue_reset_on_all(orders):
    """v156: переключение в режим «Всем сразу» — снять активные предложения очереди (заказ остаётся за водителем
    как ручное назначение; поле offer с заказов убираем)."""
    qst = qstate()
    props = qst.get("proposals") or {}
    if not props:
        return
    for k in list(props.keys()):
        o = orders.get(k)
        if isinstance(o, dict) and isinstance(o.get("offer"), dict):
            o2 = dict(o)
            o2.pop("offer", None)
            orders[k] = o2
            fb_patch(f"taxi_rozh/orders/{k}", {"offer": None})
    qst["proposals"] = {}
    ST["qst"] = qst
    log(f"Режим «Всем сразу»: предложений очереди снято: {len(props)}")
    save_qstate()


def _queue_poll_locked(orders, keys, seen, wm, new_keys, qcfg):
    """v156 (Q1–Q8): цикл раздачи в режиме «По очереди» (вызывается из _poll_orders_locked под STATE_LOCK).
    Очередь: карусель по активным водителям (taxi_users.status=='ok') в порядке taxi_rozh/drivers; таймаут/отказ ->
    следующий; полный круг -> принудительно первому отказавшемуся (без кнопки «Отклонить»); обратка сильнее очереди;
    гео-приоритет при done (ближайший неразданный заказ по live-треку, иначе обычная карусель)."""
    now_ms = _q_now_ms()
    timeout = int(qcfg.get("timeout") or Q_TIMEOUT_DEFAULT)
    to_ms = timeout * 1000
    bh_on = bool(qcfg.get("backhaulOn", True))
    bh_pts = qcfg.get("backhaulPoints") or []
    bh_groups = qcfg.get("backhaulGroups") or []
    qst = qstate()
    props = qst["proposals"]
    asg = ST.get("asg")
    if not isinstance(asg, dict):
        asg = {}
    ST["asg"] = asg
    asg_before = dict(asg)
    state_changed = False
    q_changed = False

    def _open(o_):
        return isinstance(o_, dict) and str(o_.get("status") or "") not in ("done", "dec")

    def _drv(o_):
        d_ = o_.get("drvId") if isinstance(o_, dict) else None
        return "" if d_ in (None, "") else str(d_)

    def _status(o_):
        return str(o_.get("status") or "") if isinstance(o_, dict) else ""

    # --- 1) taxi_users + drivers: состав очереди, фильтры paused/fired, push-токены ---
    try:
        tu = fb_get("taxi_users")
    except FbError as e:
        log(f"очередь: taxi_users не прочитан — цикл пропущен: {e}")
        return
    if not isinstance(tu, dict):
        tu = {}
    try:
        drivers_raw = fb_get("taxi_rozh/drivers")
    except FbError as e:
        log(f"очередь: drivers не прочитан — цикл пропущен: {e}")
        return
    if drivers_raw is None:
        drivers_raw = {}
    # v156-fix5 (P1/P6): одно чтение taxi_rozh/drv на цикл; на линии = drv/<uid>/me/onShift === true
    try:
        _drv_raw = fb_get("taxi_rozh/drv")
    except FbError as e:
        log(f"очередь: drv не прочитан — цикл пропущен: {e}")
        return
    _drv_src = _drv_raw if _q_drv_has_me(_drv_raw) else None
    members_ok = _q_members(tu, drivers_raw, _drv_src, only_shift=False)
    members = _q_members(tu, drivers_raw, _drv_src)
    n_ok = len(members_ok)
    drv_by_uid, drv_by_max = drv_status_skip(tu)
    drv_paused = _drv_paused_map(drivers_raw)
    push_tokens = collect_push_tokens(tu) if fcm_enabled() else []

    def _paused(t_):
        if not t_:
            return True
        if drv_by_uid.get(str(t_)) in DRV_SKIP_STATUS:
            return True
        if isinstance(drv_paused, dict) and drv_paused.get(str(t_)):
            return True
        return False

    # --- 2) asg: baseline известных заказов + внешние (ручные) назначения/снятия ---
    for k in sorted(keys):
        o = orders.get(k)
        if not _open(o):
            continue
        nd = _drv(o)
        if k not in asg:
            if k in seen:
                asg[k] = nd
            continue
        od = str(asg.get(k) or "")
        if od == nd:
            continue
        asg[k] = nd
        state_changed = True
        if k in props:
            props.pop(k, None)
            q_changed = True
        if isinstance(o.get("offer"), dict):
            o2 = dict(o)
            o2.pop("offer", None)
            orders[k] = o2
            fb_patch(f"taxi_rozh/orders/{k}", {"offer": None})
        if nd and not _paused(nd):
            send_driver_notice(nd, assign_body_for(o), "order_assigned", k, tokens=push_tokens)
        if od and od != nd and not _paused(od):
            send_driver_notice(od, unassign_body_for(o), "order_unassigned", k, tokens=push_tokens)
        log(f"Заказ {k}: ручное назначение {od or '—'} -> {nd or '—'} (вне очереди)")

    # --- 3) позиции водителей из live-трека (для гео-приоритета при done) ---
    qpos = ST.get("qpos")
    if not isinstance(qpos, dict):
        qpos = {}
    ST["qpos"] = qpos
    for k in sorted(keys):
        o = orders.get(k)
        if not isinstance(o, dict):
            continue
        if _status(o) not in ("acc", "way"):
            continue
        d_ = _drv(o)
        tk = o.get("trackKey")
        if not d_ or not tk:
            continue
        tr = _q_get(f"taxi_rozh/track/{k}/{tk}")
        if not isinstance(tr, dict) or tr.get("lat") is None or tr.get("lon") is None:
            continue
        try:
            la, lo, tt = float(tr.get("lat")), float(tr.get("lon")), int(float(tr.get("t") or 0))
        except Exception:
            continue
        if not (-90.0 <= la <= 90.0 and -180.0 <= lo <= 180.0):
            continue
        old = qpos.get(d_)
        try:
            old_t = int(float(old[2])) if (isinstance(old, (list, tuple)) and len(old) >= 3) else -1
        except Exception:
            old_t = -1
        if tt >= old_t:
            qpos[d_] = [la, lo, tt]

    # --- 4) снимок статусов: события done (кто завершил заказ) ---
    qstat = ST.get("qstat")
    if not isinstance(qstat, dict):
        qstat = {}
    done_events = []
    new_stat = {}
    for k in sorted(keys):
        o = orders.get(k)
        if not isinstance(o, dict):
            continue
        st = _status(o)
        d_ = _drv(o)
        prev = qstat.get(k) if isinstance(qstat.get(k), dict) else None
        if st == "done" and prev and prev.get("s") in ("new", "acc", "way") and d_ and str(prev.get("d") or "") == d_:
            done_events.append((k, d_))
        if st not in ("done", "dec"):
            new_stat[k] = {"s": st, "d": d_}
    ST["qstat"] = new_stat

    geo_box = [None]

    def _geo():
        if geo_box[0] is None:
            geo_box[0] = _q_geo_prep(_q_get("taxi_rozh/geo"))
        return geo_box[0]

    def _rej_marker(order_key, uid_):
        v = _q_get(f"taxi_rozh/drv/{uid_}/rej/{order_key}")
        if v in (None, "", False, 0):
            return 0
        try:
            return int(float(v))
        except Exception:
            return 1

    def _copy_of(order_key, uid_):
        c = _q_get(f"taxi_rozh/drv/{uid_}/orders/{order_key}")
        return c if isinstance(c, dict) else None

    def _new_offer(order_key, o, drv_id, kind, rejected, rejected_at, forced, advance_ptr):
        """Создать/заменить предложение заказа order_key водителю drv_id (RTDB + копия + уведомление)."""
        nonlocal q_changed, state_changed
        now2 = _q_now_ms()
        uid_ = str(drv_id)
        offer = {"uid": uid_, "at": now2, "until": now2 + to_ms, "forced": bool(forced), "kind": kind,
                 "timeout": timeout}
        prop = {"uid": uid_, "assignedAt": now2, "expireAt": now2 + to_ms, "forced": bool(forced), "kind": kind,
                "rejected": list(rejected or []), "rejectedAt": dict(rejected_at or {}), "round": 1,
                "timeout": timeout}
        prev_uid = _drv(orders.get(order_key))
        if forced:
            text, typ = forced_body_for(o), "order_forced"
        else:
            text, typ = offer_body_for(o, timeout, kind), "order_offered"
        new_o = dict(o) if isinstance(o, dict) else {}
        new_o["drvId"] = uid_
        new_o["offer"] = dict(offer)
        fb_patch(f"taxi_rozh/orders/{order_key}", {"drvId": uid_, "offer": dict(offer)})
        fb_put(f"taxi_rozh/drv/{uid_}/orders/{order_key}", new_o)
        if prev_uid and prev_uid != uid_:
            fb_put(f"taxi_rozh/drv/{prev_uid}/orders/{order_key}", None)
        orders[order_key] = new_o
        props[order_key] = prop
        asg[str(order_key)] = uid_
        q_changed = True
        state_changed = True
        if advance_ptr:
            try:
                qst["lastDriver"] = uid_
                qst["lastIdx"] = members.index(uid_)
            except ValueError:
                pass
        sent, failed = send_driver_notice(uid_, text, typ, order_key, tokens=push_tokens)
        log(f"Заказ {order_key}: предложен водителю {uid_} ({kind}{', принудительно' if forced else ''}); уведомлено каналов: {sent}"
            + (f", ошибок {failed}" if failed else ""))
        return sent, failed

    def _next_offer_or_force(order_key, o, rejected, rejected_at):
        """Передать заказ следующему по кругу (кроме rejected); все отказались -> принудительно первому отказавшемуся.
        Если назначить некого (очередь пуста / отказавшиеся выбыли) — предложение снимается, заказ снова свободен."""
        nonlocal state_changed
        nd, _idx = _q_next_by_circle(qst, members, rejected)
        if nd:
            _new_offer(order_key, o, nd, "queue", rejected, rejected_at, False, True)
            return True
        forced_drv = None
        for r_ in rejected:
            if r_ in members:
                forced_drv = r_
                break
        if forced_drv:
            _new_offer(order_key, o, forced_drv, "forced", rejected, rejected_at, True, False)
            log(f"Заказ {order_key}: полный круг — назначен принудительно водителю {forced_drv}")
            return True
        props.pop(order_key, None)
        prev_uid = _drv(orders.get(order_key))
        if prev_uid:
            fb_put(f"taxi_rozh/drv/{prev_uid}/orders/{order_key}", None)
        o3 = dict(o) if isinstance(o, dict) else {}
        o3["drvId"] = None
        o3.pop("offer", None)
        orders[order_key] = o3
        fb_patch(f"taxi_rozh/orders/{order_key}", {"drvId": None, "offer": None})
        asg[str(order_key)] = ""
        state_changed = True
        if not members:
            log(f"Раздача: на линии никого — заказ {order_key} ждёт (всего ok: {n_ok})")
        else:
            log(f"Заказ {order_key}: назначить некого (очередь пуста/все отказавшиеся не на линии) — предложение снято, заказ снова свободен")
        return False

    # --- 5) активные предложения: принятие / ручное вмешательство / отказ / таймаут ---
    for order_key in list(props.keys()):
        prop = props.get(order_key)
        if not isinstance(prop, dict):
            props.pop(order_key, None)
            q_changed = True
            continue
        o = orders.get(order_key)
        uid_ = str(prop.get("uid") or "")
        if not _open(o) or not uid_:
            props.pop(order_key, None)
            q_changed = True
            continue
        prop_forced = bool(prop.get("forced"))
        st = _status(o)
        # 5a) принятие: статус заказа acc/way (или копия у водителя acc/way/done со statusT >= assignedAt)
        accepted = st in ("acc", "way")
        _cp = _copy_of(order_key, uid_) if st == "new" else None   # v156-fix2: копия водителя (принятие и отказ, если маркер rej запрещён правилами)
        if not accepted and isinstance(_cp, dict):
            c = _cp
            if str(c.get("status") or "") in ("acc", "way", "done"):
                try:
                    stt = int(float(c.get("statusT") or 0))
                except Exception:
                    stt = 0
                if stt >= int(float(prop.get("assignedAt") or 0)):
                    accepted = True
        if accepted:
            props.pop(order_key, None)
            q_changed = True
            if isinstance(o.get("offer"), dict):
                o2 = dict(o)
                o2.pop("offer", None)
                orders[order_key] = o2
                fb_patch(f"taxi_rozh/orders/{order_key}", {"offer": None})
            asg[str(order_key)] = uid_
            log(f"Заказ {order_key}: водитель {uid_} принял — предложение снято")
            continue
        # 5b) ручное переназначение (drvId изменился не нами) — уже обработано в шаге 2
        if _drv(o) != uid_:
            props.pop(order_key, None)
            q_changed = True
            continue
        # 5c) отказ водителя (маркер drv/<uid>/rej/<k> или rejectedBy[uid] >= assignedAt)
        rej_ts = _rej_marker(order_key, uid_)
        if not rej_ts:
            rb = o.get("rejectedBy")
            if isinstance(rb, dict):
                try:
                    t_rb = int(float(rb.get(uid_) or 0))
                    if t_rb >= int(float(prop.get("assignedAt") or 0)):
                        rej_ts = t_rb
                except Exception:
                    pass
        if not rej_ts and isinstance(_cp, dict):
            # v156-fix2: отказ мог не дойти маркером (правила запрещают запись drv/<uid>/rej) — смотрим копию водителя
            rbc = _cp.get("rejectedBy")
            if isinstance(rbc, dict):
                try:
                    t_c = int(float(rbc.get(uid_) or 0))
                    if t_c >= int(float(prop.get("assignedAt") or 0)):
                        rej_ts = t_c
                except Exception:
                    pass
        if rej_ts:
            if prop_forced:
                # принудительное назначение отклонить нельзя — маркер игнорируем и чистим
                fb_put(f"taxi_rozh/drv/{uid_}/rej/{order_key}", None)
                continue
            rb = dict(o.get("rejectedBy")) if isinstance(o.get("rejectedBy"), dict) else {}
            rb[uid_] = rej_ts
            o2 = dict(o)
            o2["rejectedBy"] = rb
            orders[order_key] = o2
            fb_patch(f"taxi_rozh/orders/{order_key}", {"rejectedBy": rb})
            fb_put(f"taxi_rozh/drv/{uid_}/rej/{order_key}", None)
            rejected = list(prop.get("rejected") or [])
            if uid_ not in rejected:
                rejected.append(uid_)
            rejected_at = dict(prop.get("rejectedAt") or {})
            rejected_at[uid_] = rej_ts
            props.pop(order_key, None)
            q_changed = True
            log(f"Заказ {order_key}: водитель {uid_} отклонил — передаю дальше")
            _next_offer_or_force(order_key, orders.get(order_key) or o2, rejected, rejected_at)
            continue
        # 5d) таймаут (у принудительного предложения таймаута нет)
        if prop_forced:
            continue
        try:
            exp = int(float(prop.get("expireAt") or 0))
        except Exception:
            exp = 0
        if now_ms >= exp:
            rejected = list(prop.get("rejected") or [])
            if uid_ not in rejected:
                rejected.append(uid_)
            rejected_at = dict(prop.get("rejectedAt") or {})
            rejected_at[uid_] = now_ms
            props.pop(order_key, None)
            q_changed = True
            log(f"Заказ {order_key}: водитель {uid_} не ответил за {timeout} с — передаю дальше")
            _next_offer_or_force(order_key, orders.get(order_key) or o, rejected, rejected_at)
            continue

    # 5e) отказ от ручного назначения (заказ с drvId, но без предложения очереди)
    for k in sorted(keys):
        if k in props:
            continue
        o = orders.get(k)
        if not _open(o) or _status(o) != "new":
            continue
        d_ = _drv(o)
        if not d_:
            continue
        rej_ts = _rej_marker(k, d_)
        if not rej_ts:
            # v156-fix2: отказ по копии водителя (rejectedBy), если маркер rej не записался из-за правил
            c5 = _copy_of(k, d_)
            rbc5 = c5.get("rejectedBy") if isinstance(c5, dict) else None
            if isinstance(rbc5, dict):
                try:
                    rej_ts = int(float(rbc5.get(d_) or 0))
                except Exception:
                    rej_ts = 0
        if not rej_ts:
            continue
        rb = dict(o.get("rejectedBy")) if isinstance(o.get("rejectedBy"), dict) else {}
        rb[d_] = rej_ts
        o2 = dict(o)
        o2["rejectedBy"] = rb
        orders[k] = o2
        fb_patch(f"taxi_rozh/orders/{k}", {"rejectedBy": rb})
        fb_put(f"taxi_rozh/drv/{d_}/rej/{k}", None)
        log(f"Заказ {k}: водитель {d_} отклонил ручное назначение — запускаю очередь")
        _next_offer_or_force(k, o2, [d_], {d_: rej_ts})

    def _undistributed():
        out_ = []
        for k2 in keys:
            if k2 in props:
                continue
            o2 = orders.get(k2)
            if _open(o2) and _status(o2) == "new" and not _drv(o2):
                try:
                    c2 = int(float(o2.get("created") or 0))
                except Exception:
                    c2 = 0
                out_.append((c2, str(k2), o2))
        out_.sort(key=lambda x: (x[0], x[1]))
        return out_

    # --- 6) гео-приоритет: водитель завершил заказ (done) -> ближайший неразданный заказ ему вне очереди ---
    for done_k, done_drv in done_events:
        if done_drv not in members or _paused(done_drv):
            continue
        und = _undistributed()
        if not und:
            continue
        pos = qpos.get(done_drv)
        pos_ok = False
        if isinstance(pos, (list, tuple)) and len(pos) >= 3:
            try:
                pos_ok = (now_ms - int(float(pos[2]))) <= Q_POS_MAX_AGE_MS
            except Exception:
                pos_ok = False
        if not pos_ok:
            log(f"Заказ {done_k}: водитель {done_drv} завершил заказ; трека нет — гео-приоритет не применяется (обычная очередь)")
            continue
        gidx, gkeys = _geo()
        best = None
        for c2, k2, o2 in und:
            coords = _q_point_coords(o2.get("from") or o2.get("addr") or o2.get("ot"), gidx, gkeys)
            if not coords:
                continue
            dist = _q_dist_m((float(pos[0]), float(pos[1])), coords)
            if best is None or dist < best[0]:
                best = (dist, k2, o2)
        if best is None:
            log(f"Заказ {done_k}: водитель {done_drv} завершил заказ; координаты «Откуда» не найдены — обычная очередь")
            continue
        dist, k2, o2 = best
        log(f"Заказ {k2}: гео-приоритет — водитель {done_drv} завершил {done_k}, ближайший неразданный заказ ({int(dist)} м)")
        _new_offer(k2, orders.get(k2) or o2, done_drv, "geo", [], {}, False, True)

    # --- 7) новые заказы (created > wm, ещё не в seen) ---
    wm_blocked = False
    for k, created in new_keys:
        o = orders.get(k)
        if not _open(o):
            seen.add(k)
            if not wm_blocked:
                wm = max(wm, created)
                ST["wm"] = wm
            state_changed = True
            continue
        if k in props:
            # уже предложен (гео-приоритетом в этом же цикле)
            seen.add(k)
            if not wm_blocked:
                wm = max(wm, created)
                ST["wm"] = wm
            state_changed = True
            continue
        d_ = _drv(o)
        if d_:
            # ручное назначение при создании (как v154-fix2 T5): личное уведомление только назначенному
            if _paused(d_):
                log(f"Заказ {k}: назначен водителю {d_}, но он снят с линии/отстранён — уведомление не шлём")
                seen.add(k)
                asg[str(k)] = d_
                if not wm_blocked:
                    wm = max(wm, created)
                    ST["wm"] = wm
                state_changed = True
                continue
            sent1, failed1 = send_driver_notice(d_, assign_body_for(o), "order_assigned", k, tokens=push_tokens)
            if sent1 > 0 or failed1 == 0:
                seen.add(k)
                asg[str(k)] = d_
                if not wm_blocked:
                    wm = max(wm, created)
                    ST["wm"] = wm
                state_changed = True
            else:
                log(f"Заказ {k}: уведомление о назначении не доставлено (временная ошибка) — повтор на следующем цикле")
                wm_blocked = True
            continue
        offered = False
        if bh_on:
            bh_drv = _q_find_backhaul(o, orders, keys, members, bh_pts, _geo(), bh_groups)
            if bh_drv:
                _new_offer(k, o, bh_drv, "backhaul", [], {}, False, False)
                offered = True
        if not offered and members:
            nd, _ix = _q_next_by_circle(qst, members, [])
            if nd:
                _new_offer(k, o, nd, "queue", [], {}, False, True)
                offered = True
        if not offered:
            log(f"Раздача: на линии никого — заказ {k} ждёт (всего ok: {n_ok})")
        seen.add(k)
        if not wm_blocked:
            wm = max(wm, created)
            ST["wm"] = wm
        state_changed = True

    # --- 8) неразданные заказы (new, без водителя, без предложения) -> карусель ---
    und = _undistributed()
    if und:
        if members:
            for c2, k2, o2 in und:
                nd, _ix = _q_next_by_circle(qst, members, [])
                if not nd:
                    break
                _new_offer(k2, orders.get(k2) or o2, nd, "queue", [], {}, False, True)
                if k2 not in seen:
                    seen.add(k2)
                    if c2 > wm:
                        wm = c2
                        ST["wm"] = wm
                    state_changed = True
        else:
            for _c2, _k2, _o2 in und:
                log(f"Раздача: на линии никого — заказ {_k2} ждёт (всего ok: {n_ok})")

    # --- 9) финализация: asg только по открытым заказам; сохраняем состояние ---
    fin = {}
    for k in keys:
        o = orders.get(k)
        if _open(o) and k in asg:
            fin[str(k)] = str(asg.get(k) or "")
    if fin != asg_before:
        ST["asg"] = fin
        state_changed = True
    if state_changed:
        ST["seen"] = sorted(seen)[-SEEN_LIMIT:]
        ST["wm"] = int(wm or 0)
        save_state(ST)
    if q_changed:
        ST["qst"] = qst
        save_qstate()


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
    # ---- v156: режим раздачи taxi_rozh/settings (all — как раньше; queue — очередь-карусель) ----
    _qcfg = queue_settings(_q_get("taxi_rozh/settings"))
    if _qcfg["mode"] == "queue":
        _queue_poll_locked(orders, keys, seen, wm, new_keys, _qcfg)
        return
    if isinstance(ST.get("qst"), dict) and (ST.get("qst") or {}).get("proposals"):
        _queue_reset_on_all(orders)
    # ---- v154-fix2 (T5): карта назначений asg[order]=drvId (персистится в maxState) ----
    asg = ST.get("asg")
    if not isinstance(asg, dict):
        asg = {}
    def _o_drv(o):
        d = o.get("drvId") if isinstance(o, dict) else None
        return "" if d in (None, "") else str(d)
    def _o_open(o):
        return isinstance(o, dict) and str(o.get("status") or "") not in ("done", "dec")
    for k in keys:   # baseline для уже известных (seen) открытых заказов после обновления кода — без уведомлений
        o = orders.get(k)
        if k not in asg and k in seen and _o_open(o):
            asg[k] = _o_drv(o)
    asg_events = []   # (k, old_drv, new_drv): переназначения у известных открытых заказов
    for k in sorted(keys):
        if not _o_open(orders.get(k)):
            continue
        if k in asg:
            nd = _o_drv(orders.get(k))
            od = str(asg.get(k) or "")
            if od != nd:
                asg_events.append((k, od, nd))
    # v156 (all): открытые заказы «new» с водителем — кандидаты на отказ (маркер drv/<uid>/rej/<order>)
    _rej_orders = []
    for k in sorted(keys):
        o = orders.get(k)
        if _o_open(o) and str(o.get("status") or "") == "new" and _o_drv(o):
            _rej_orders.append((k, _o_drv(o)))
    _rej_handled = set()
    _need = bool(new_keys) or bool(asg_events) or bool(_rej_orders)
    # v156-fix5 (P7): одно чтение taxi_rozh/drv на цикл — onShift для all-режима (drv_all_ok=False -> fail-open, как раньше)
    drv_all = None
    drv_all_ok = False
    if _need:
        try:
            drv_all = fb_get("taxi_rozh/drv")
            drv_all_ok = _q_drv_has_me(drv_all)
        except FbError as e:
            log(f"рассылка: drv не прочитан (onShift не проверен): {e}")
            drv_all = None
    push_tokens = []
    tu_cache = [None, False]   # [taxi_users, загружено ли] — один fb_get("taxi_users") на цикл (D5 + push-токены + T5)
    if _need and fcm_enabled():
        try:
            tu_cache = [fb_get("taxi_users"), True]
        except FbError as e:
            log(f"push: taxi_users не прочитан: {e}")
            tu_cache = [None, True]
        push_tokens = collect_push_tokens(tu_cache[0])
        if not push_tokens and new_keys:
            push_no_subs_notice()   # v153-fix1 (F2.1): в логах видно, что push не отправляется — подписок нет
    drv_by_uid, drv_by_max = {}, {}
    drv_paused = None
    _tu = None
    if _need:
        _chats_now = ST.get("chats") or {}
        _active_chats = {u: c for u, c in _chats_now.items() if not (isinstance(c, dict) and c.get("muted"))}
        _linked = [str(c.get("uid")) for c in _active_chats.values() if isinstance(c, dict) and c.get("uid")]
        if not tu_cache[1] and (_active_chats or _linked or drv_all_ok):
            try:
                tu_cache = [fb_get("taxi_users"), True]
            except FbError as e:
                log(f"рассылка: taxi_users не прочитан (статусы водителей не проверены): {e}")
                tu_cache = [None, True]
        _tu = tu_cache[0] if tu_cache[1] else None
        if tu_cache[1]:
            drv_by_uid, drv_by_max = drv_status_skip(_tu)
        # v154-fix1 (T1): для привязанных MAX-чатов, чья цель не найдена в taxi_users (ручные/удалённые),
        # читаем taxi_rozh/drivers (paused ручных); ошибка чтения -> fail-open (шлём)
        if _linked and any((not isinstance(_tu, dict)) or (x not in _tu) for x in _linked):
            try:
                drv_paused = _drv_paused_map(fb_get("taxi_rozh/drivers"))
            except FbError as e:
                log(f"рассылка: drivers не прочитан (статусы ручных водителей не проверены): {e}")
                drv_paused = None
    def _target_paused(t):
        # v154-fix2 (T5): paused/fired target -> не уведомлять; ошибка чтения -> fail-open (уведомляем)
        if not t:
            return True
        if drv_by_uid.get(str(t)) in DRV_SKIP_STATUS:
            return True
        if isinstance(drv_paused, dict) and drv_paused.get(str(t)):
            return True
        return False
    delivered = 0
    # ---- v156 (all): отказ водителя от ручного назначения -> снять назначение и разослать всем активным, кроме него ----
    if _rej_orders:
        _drv_all = drv_all if isinstance(drv_all, dict) else _q_get("taxi_rozh/drv")
        if isinstance(_drv_all, dict):
            for k, d_ in _rej_orders:
                ent = _drv_all.get(d_)
                rej = ent.get("rej") if isinstance(ent, dict) else None
                raw_ts = rej.get(k) if isinstance(rej, dict) else None
                if raw_ts in (None, "", False, 0):
                    # v156-fix2: отказ по копии заказа водителя (rejectedBy), если маркер rej не записался (правила)
                    co_ = ent.get("orders") if isinstance(ent, dict) else None
                    ck_ = co_.get(k) if isinstance(co_, dict) else None
                    rbc_ = ck_.get("rejectedBy") if isinstance(ck_, dict) else None
                    raw_ts = rbc_.get(d_) if isinstance(rbc_, dict) else None
                if raw_ts in (None, "", False, 0):
                    continue
                o = orders.get(k)
                if not _o_open(o) or _o_drv(o) != d_:
                    continue
                try:
                    ts = int(float(raw_ts))
                except Exception:
                    ts = int(time.time() * 1000)
                rb = dict(o.get("rejectedBy")) if isinstance(o.get("rejectedBy"), dict) else {}
                rb[d_] = ts
                o2 = dict(o)
                o2["rejectedBy"] = rb
                o2["drvId"] = None
                o2.pop("offer", None)
                orders[k] = o2
                fb_patch(f"taxi_rozh/orders/{k}", {"rejectedBy": rb, "drvId": None, "offer": None})
                fb_put(f"taxi_rozh/drv/{d_}/rej/{k}", None)
                fb_put(f"taxi_rozh/drv/{d_}/orders/{k}", None)
                asg[k] = ""
                _rej_handled.add(k)
                log(f"Заказ {k}: водитель {d_} отклонил назначение (режим «всем сразу») — заказ снова свободен")
                try:
                    delivered += _q_broadcast_free(k, o2, d_, push_tokens, _tu, drv_by_uid, drv_by_max, drv_paused, drv_all=drv_all)
                except Exception as e:
                    log(f"Заказ {k}: ошибка повторной рассылки после отказа: {e!r}")
    wm_blocked = False  # после первого провала в цикле wm не двигаем: недоставленный заказ не должен «сгореть»
    for k, created in new_keys:
        if k in _rej_handled:
            seen.add(k)
            ST["seen"] = sorted(seen)[-SEEN_LIMIT:]
            if not wm_blocked:
                ST["wm"] = max(wm, created)
                wm = ST["wm"]
            save_state(ST)
            continue
        o = orders.get(k)
        _drv = _o_drv(o)
        if _drv:
            # v154-fix2 (T5): заказ создан уже с водителем -> уведомляем ТОЛЬКО назначенного (MAX по привязке + FCM), не рассылаем всем
            if _target_paused(_drv):
                log(f"Заказ {k}: назначен водителю {_drv}, но он снят с линии/отстранён — уведомление не шлём")
                seen.add(k)
                ST["seen"] = sorted(seen)[-SEEN_LIMIT:]
                if not wm_blocked:
                    ST["wm"] = max(wm, created)
                    wm = ST["wm"]
                asg[k] = _drv
                save_state(ST)
                continue
            sent1, failed1 = send_driver_notice(_drv, assign_body_for(o), "order_assigned", k, tokens=push_tokens)
            if sent1 > 0 or failed1 == 0:
                delivered += sent1
                seen.add(k)
                ST["seen"] = sorted(seen)[-SEEN_LIMIT:]
                if not wm_blocked:
                    ST["wm"] = max(wm, created)
                    wm = ST["wm"]
                asg[k] = _drv
                save_state(ST)
            else:
                log(f"Заказ {k}: уведомление о назначении не доставлено (временная ошибка) — повтор на следующем цикле")
                wm_blocked = True
            continue
        text = fmt_order(k, o)
        _chats_all_src = ST.get("chats") or {}
        chats = {u: c for u, c in _chats_all_src.items()
                 if not (isinstance(c, dict) and c.get("muted"))}
        # v156-fix5 (P7): «всем сразу» — предложение только ok-водителям на линии (onShift=true)
        _noshift = bool(drv_all_ok and _q_onshift_ok_count(_tu, drv_all) == 0)
        if _noshift:
            chats = {}
        elif chats:
            _n_all = len(chats)
            _kept = {}
            _n_link = 0
            _n_shift = 0
            for _u, _c in chats.items():
                if drv_chat_skipped(_u, drv_by_uid, drv_by_max):
                    continue
                _sk, _why = max_link_skip(_chats_all_src, _u, _tu, drv_paused)   # v154-fix1 (T1)
                if _sk:
                    _n_link += 1
                    continue
                if not _q_chat_onshift(_chats_all_src, _u, drv_all):
                    _n_shift += 1
                    continue
                _kept[_u] = _c
            if len(_kept) < _n_all:
                log(f"Заказ {k}: снятые с линии/отстранённые пропущены: {_n_all - len(_kept)}" + (f" (по привязке MAX: {_n_link})" if _n_link else "") + (f" (не на смене: {_n_shift})" if _n_shift else ""))
            chats = _kept
        _ptok = _q_filter_push_tokens(push_tokens, drv_all)
        if not chats:
            push_sent = 0
            if _ptok:
                try:
                    push_sent = send_order_pushes(k, o, _ptok)[0]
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
            elif _ptok and any(t[3] not in (ST.get("fcmDead") or {}) for t in _ptok):
                # живые push-токены есть, но отправка не удалась (временная ошибка) — повторим на след. цикле
                log(f"Заказ {k}: push не доставлен (временная ошибка) — повтор на следующем цикле")
                wm_blocked = True
            elif _noshift:
                if not wm_blocked:
                    log(f"Раздача: на линии никого — заказ {k} ждёт (всего ok: {_q_ok_user_count(_tu)})")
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
        if _ptok:
            try:
                push_sent = send_order_pushes(k, o, _ptok)[0]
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
    for k, _c in new_keys:   # новые заказы, обработанные рассылкой/пропуском -> в карту назначений (drvId пуст)
        if k in seen and k not in asg:
            asg[k] = _o_drv(orders.get(k))
    # ---- v154-fix2 (T5): переназначения у существующих открытых заказов ----
    for k, od, nd in asg_events:
        o = orders.get(k)
        if not _o_open(o):
            continue
        committed = True
        if nd:
            if _target_paused(nd):
                log(f"Заказ {k}: переназначен водителю {nd}, но он снят с линии/отстранён — уведомление не шлём")
            else:
                sent1, failed1 = send_driver_notice(nd, assign_body_for(o), "order_assigned", k, tokens=push_tokens)
                if sent1 == 0 and failed1 > 0:
                    committed = False
        if od and od != nd:
            if _target_paused(od):
                pass   # прежнему снятому/отстранённому «с вас сняли заказ» не шлём
            else:
                sent2, failed2 = send_driver_notice(od, unassign_body_for(o), "order_unassigned", k, tokens=push_tokens)
                if sent2 == 0 and failed2 > 0:
                    committed = False
        if committed:
            asg[k] = nd
            save_state(ST)
        else:
            log(f"Заказ {k}: уведомление о переназначении не доставлено (временная ошибка) — повтор на следующем цикле")
    # ---- карта назначений: только открытые известные заказы (закрытые забываем) ----
    fin = {}
    for k in keys:
        if _o_open(orders.get(k)) and k in asg:
            fin[k] = str(asg.get(k) or "")
    if fin != (ST.get("asg") or {}):
        ST["asg"] = fin
        save_state(ST)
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

def _subscribe(uid, source, payload=None):
    if not uid:
        return
    uid = str(uid)
    ch = ST["chats"].get(uid)
    if not ch or not isinstance(ch, dict):
        ST["chats"][uid] = {"t": int(time.time()), "muted": 0}
        if payload:
            _lk = _bind_max_link(payload)   # v154-fix1 (T1): deep link ?start=<id> -> привязка MAX user_id к водителю
            if _lk:
                ST["chats"][uid]["uid"] = _lk
                log(f"MAX привязан: {uid} -> {_lk}")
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
        if payload:
            _lk = _bind_max_link(payload)
            if _lk and ch.get("uid") != _lk:
                ch["uid"] = _lk
                save_state(ST)
                log(f"MAX привязан: {uid} -> {_lk}")
            elif not _lk:
                log(f"MAX привязка: payload не распознан как водитель ({source}) — без изменений")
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
                raw_text = str(body.get("text") or "").strip()
            except Exception:
                raw_text = ""
            text = raw_text.lower()
            if mid:
                if mid in _seen_mids:
                    return
                _remember_mid(mid)
            if uid and text in ("/start", "start", "старт"):
                _subscribe(uid, "message_created")
            elif uid and text.startswith("/start "):
                _subscribe(uid, "message_created", raw_text[7:].strip())   # v154-fix1 (T1): /start <payload> (регистр сохранён)
            elif uid and text in ("стоп", "/стоп", "/stop", "stop"):
                # v156-fix5 (P8): отписка текстом «стоп» (/стоп, /stop, stop, регистр любой) — только в своём чате
                _cid = msg.get("chat_id")
                if _cid in (None, "") and isinstance(msg.get("chat"), dict):
                    _cid = msg["chat"].get("chat_id")
                if _cid not in (None, "") and str(_cid) != str(uid):
                    log(f"стоп-команда из чужого чата ({_cid} от {uid}) — игнорирую")
                else:
                    _unsubscribe(uid, "стоп-команда")
                    max_send(uid, "Вы отписаны от уведомлений Такси Рождествено")
                    log(f"Подписчик {uid} отписался командой «стоп»")
        elif ut == "bot_started":
            _subscribe(_uid_from_upd(upd), "bot_started", upd.get("payload"))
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
    log_dispatch_status(force=True)   # v156-fix2 (D2): стартовая строка «Раздача: dispatchMode=… (settings читаются: …)»
    t_orders = 0
    while True:
        now = time.time()
        if now - t_orders >= ORDERS_SEC:
            poll_orders()
            t_orders = now
        log_dispatch_status()   # v156-fix2 (D2): не чаще раза в 60 с (троттлинг внутри)
        if MAX_MODE != "webhook":
            poll_updates()   # в webhook-режиме /updates не вызываем (MAX не даёт webhook + long polling вместе)
        time.sleep(1 + random.random())

if __name__ == "__main__":
    main()
