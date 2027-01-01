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

v156-fix11 (устойчивость/безопасность, AUD-27..30/34/44/45 + lease + ретенция):
  * MAX-рассылка FAIL-CLOSED: заказы/личные уведомления — только чатам, привязанным к валидному водителю
    (taxi_users: role='drv', status='ok', не fired) и только на смене (onShift===true); /start <uid> принимает
    только такого водителя (ручные m…, chief/disp/pending/fired/paused — отказ); один чат = один uid, дубли uid
    снимаются; /start без кода и «начать»/«привет»/help — инструкция «Отправь /start с кодом из приложения»
    (троттлинг 60 с). Непривязанные чаты заказов не получают.
  * TLS (v156-fix11a): небезопасный повтор при CERTIFICATE_VERIFY_FAILED запрещён; для MAX используется кэшированный
    контекст _max_ssl_ctx() с CA-бандлом: SSL_CERT_FILE (если файл есть) -> certifi.where() -> системный.
    При старте в лог пишется выбранный бандл и путь; ошибка сертификата -> точный текст в лог + отказ, без повтора
    с отключённой проверкой. Если провал на системном бандле, а certifi доступен — одна попытка с certifi-контекстом
    (обе с проверкой TLS). Firebase/RTDB и FCM не менялись (свой _SSL_CTX/свои вызовы). max_call повторяет только
    сетевые ошибки/таймауты (1 повтор, проверка сертификата сохраняется).
  * Webhook/health: ThreadingHTTPServer + socket timeout 10 с; секрет проверяется ДО тела (только заголовки
    X-Max-Bot-Api-Secret/X-Webhook-Secret и query ?secret=/?webhook_secret=; body-secret не принимается);
    тело <= 512 КБ; rate-limit <=30 POST/мин с IP (TCP peer, X-Forwarded-For не доверяем) -> 429; /healthz и /
    -> 200, чужие GET/POST -> 404, внутренняя ошибка -> 500; имена в логах санитизируются, значения не пишутся.
  * Трафик: orders читается инкрементально через Firebase ETag (X-Firebase-ETag: true + If-None-Match -> 304 ->
    кэш, 0 байт); taxi_users/taxi_rozh/drivers/taxi_rozh/drv — TTL-кэш Q_CACHE_TTL_SEC (7 с, внутри цикла единый
    снимок; drv инвалидируется при записях моста); READ_STATS/read_stats_snapshot + компактный лог «Чтение:» раз
    в цикл. ВАЖНО: архив ретенции лежит в taxi_users/<BOT_UID>/archive (fix14/B1: отдельный узел v9; до этого был
    maxState/archive), поэтому полное чтение taxi_users (TTL 7 с) тянет и архив; opt-in Q_USERS_SPLIT=1 читает
    taxi_users как shallow-ключи + профили по одному (без bot-узла) — включать после решения Павла (см. риски в
    отчёте; по умолчанию 0 = один GET taxi_users).
    Ретенция: done/dec старше Q_RETENTION_DAYS (14) дней -> полная копия в
    taxi_users/<BOT_UID>/archive/<orderKey> (taxi_rozh/orders_archive правилами запрещён), затем
    удаление всех drv-копий и master; <=20/цикл; при сбое архива/копий/master заказ остаётся и переносится
    на следующий цикл. Lease: taxi_users/<BOT_UID>/lease {id,t,ttl} — heartbeat раз в цикл, TTL 30 с;
    при живом чужом lease poll_orders спит (healthz/webhook работают); Q_LEASE=0 отключает.
  * FCM: 3 попытки с backoff 1-2 с на 5xx/429/сеть; 401 — сброс access_token, переполучение и 1 повтор; 400 —
    один повтор без изменений, dead только при повторном 400 с явным UNREGISTERED/INVALID_ARGUMENT; 404/410 — dead
    сразу; после исчерпания ретраев — fail, не dead. При полном сбое доставки MAX/push — тревожный лог (троттлинг
    60 с на заказ/тип/канал). Master-записи: скаляры + 6-ключевой offer = один PATCH; add-only карты
    (rejectedBy/allExcluded при отказе) — merge_maps=True (PATCH); сокращающиеся карты/waits и broadcast-offer —
    PUT подпути (полная атомарность multi-map действий — план fix12).

v156-fix12 (C1–C3, остаток аудита; index/track/PWA — не здесь):
  * C1: ограничение параллельных webhook-запросов: Q_WEBHOOK_WORKERS_MAX (int, деф. 8, мин 1, макс 64; мусор -> 8),
    пул слотов на модуле (fix13/A1: уникальные токены-объекты; сброс для тестов —
    webhook_workers_reset()).
    Health.do_POST: путь -> неблокирующий захват слота (503 «busy» БЕЗ чтения тела, WEBHOOK_STATS["overloaded"],
    троттлинг-лог «webhook 503: перегрузка …» не чаще WEBHOOK_OVERLOAD_LOG_SEC=10 с) -> rate-limit 429 -> секрет 403
    -> Content-Length 400/413 -> чтение (408/400) -> JSON 400 -> enqueue -> 200. Permit освобождается в finally
    (только если захвачен); /healthz, / и GET от пула слотов не зависят.
  * C2: гигиена fcmDead раз в FCM_DEAD_CLEANUP_SEC (3600 с) в главном цикле main — fcm_dead_housekeeping(now):
    сводка в лог (всего/просрочено > FCM_DEAD_TTL_DAYS=30 дн./свежих/без даты; без значений токенов) и удаление
    просроченных записей из ST["fcmDead"] и taxi_users/<BOT_UID>/fcmDead/<hash> (fb_put(..., None)); записи без
    числовой даты НЕ удаляются; при отсутствии BOT_UID/ошибке fb_put запись остаётся (ST и FB согласованы), лог, без
    падения; чужие профили taxi_users/<uid>/fcmTokens не трогаем (бот не chief; правила v8 не меняем).
  * C3: safe_id() — единый санитайзер идентификаторов (String(v) -> удаление всего вне [0-9A-Za-z_.-] -> лимит 128),
    как safeId в index.html (fix13/A4: без Unicode-нормализации — точная семантика index). Входящие user/chat/mid/payload
    из webhook, uid/key fcmDead, ключи путей: сырой небезопасный id
    не попадает в пути/логи/сравнения (safe_id_key — строгая проверка ключей из БД/состояния, fail-closed).
    fb_path_problem() — проверка пути Firebase перед чтением/записью (сегменты, '.'/'..', запрещённые символы,
    percent-кодирование). C4 (санитайзер картинок документов) — в index.html; в мосте своей копии/аналога нет.

v156-fix13 (A1–A4, хвосты аудита; index/track.html/PWA — не здесь):
  * A1: webhook permit-pool (уникальные токены вместо счётчика слотов): webhook_workers_acquire() выдаёт токен _WebhookPermit
    (реестр активных _WEBHOOK_ACTIVE), webhook_workers_release(токен) освобождает слот ТОЛЬКО для токена из реестра;
    повторный/чужой/None release -> False + предупреждение в лог (троттлинг WEBHOOK_BAD_RELEASE_LOG_SEC=10 с) и счётчик
    bad, лимит/реестр не меняются (двойной release не раздувает лимит). Внешний API, 503 «busy»/stats overloaded/лог
    перегрузки и порядок проверок — как в fix12.
  * A2: runtime verify-ошибка в max_call при рабочем TLS (state=ok; после безопасного fallback system→certifi, если
    запрос всё равно не прошёл) -> TLS state=degraded + MAX_RUNTIME down (MAX off до восстановления); _max_tls_refresh()
    НЕ вызывается немедленно — перепроба уходит в ближайший max_recovery_tick (через Q_MAX_RETRY_SEC): refresh -> проба
    -> max_me -> up. Повторный verify снова деградирует. Сетевые ошибки (не verify) — прежняя логика (1 повтор max_call,
    без TLS-деградации). Без небезопасных TLS-контекстов; exit только 401, старт как раньше.
    fix14/B2: оговорка снята — деградация строгая и в system-only (certifi-кандидата нет): одно условие state != degraded,
    без исключений (см. v156-fix14 ниже).
  * A3: часовая чистка taxi_rozh/track рядом с fcm_dead_housekeeping — track_cleanup_housekeeping(now): удаление
    track/<oid>/<key> старше TRACK_CLEANUP_TTL_HOURS=24 (по created, иначе по t), кроме «активных свежих»
    (st∈{acc,way,nogps} и t<=TRACK_ACTIVE_FRESH_SEC=5 мин); fail-closed без валидного времени/битые oid,key/не-dict;
    cap TRACK_CLEANUP_MAX=200 за прогон; период TRACK_CLEANUP_SEC=3600; при ошибке fb_put запись не считается
    удалённой; лог одной строкой (всего/удалено/пропущено/осталось/кандидатов/ошибок). Права v8: track/$orderId/$k
    .write = chief | disp(ok/legacy) | drv(ok/paused с копией); бот = disp/status ok (допущение; при ином профиле
    удаления fail-closed, в сводке «ошибок N» — проверить лог после деплоя). Правила не меняем; track — общий узел.
  * A4: safe_id без Unicode-нормализации — точная семантика safeId index (String(v) -> удаление всего вне
    [0-9A-Za-z_.-] -> лимит): fullwidth/кириллица/zero-width вырезаются, production-id не меняются; '../x' -> '..x',
    '${x}' -> 'x', кавычки/теги вырезаются; '/' и '..' в пути не попадают (fb_path_problem + safe_id_key).

v156-fix14 (B1–B2, миграция кода на правила v9; очередь/UI — в index.html):
  * B1a: lease/archive вынесены из maxState: lease_path() = taxi_users/<BOT_UID>/lease, archive_path_for(k) =
    taxi_users/<BOT_UID>/archive/<orderKey>. Старые пути maxState/lease и maxState/archive БОЛЬШЕ НЕ ПИШУТСЯ
    (save_state PATCH по-прежнему только maxState/maxSubs, lease/archive в _fb_state_obj не входят).
  * B1b: fcmCleanup (v9): при мёртвом токене (404/410/UNREGISTERED/INVALID_ARGUMENT) _mark_fcm_dead пишет fcmDead и
    сразу чистит токен по маркеру: fb_put(taxi_users/<BOT_UID>/fcmCleanup/<uid>/<key>, true) -> fb_put(
    taxi_users/<uid>/fcmTokens/<key>, null) -> СРАЗУ fb_put(маркер, null) (в т.ч. если токена уже не было). Маркер не
    живёт дольше чистки: если удалить токен не удалось — маркер остаётся для повтора. fcm_cleanup_housekeeping(now)
    (раз в FCM_CLEANUP_SEC=3600 с, cap FCM_CLEANUP_MAX=200, вызывается из main после fcm_dead_housekeeping) читает
    taxi_users/<BOT_UID>/fcmCleanup и для старых маркеров повторяет чистку (удалить токен -> снять маркер); битые
    uid/key/значения — skipped (fail-closed). Безопасные id — safe_id_key; сырые ключи не логируются.
  * B1c: чистка track — только ПО КЛЮЧАМ: fb_put('taxi_rozh/track/<oid>/<key>', None); track/<oid> целиком и track
    не удаляются (DENY и в v9); fail-closed по времени (TTL 24 ч), как в fix13/A3. В v9 бот вправе удалять
    track/<oid>/<key> независимо от профиля (явная bot-ветка только на !newData.exists()).
  * B2: строгая деградация TLS MAX: runtime verify-ошибка в max_call (после безопасного fallback system→certifi,
    если он применим) -> TLS state=degraded + MAX_RUNTIME down при ОДНОМ условии state != degraded — в т.ч. в режиме
    «только системный бандл, certifi-кандидата нет» (system-only). Подсказка Build Command в логе остаётся;
    _max_tls_refresh() в max_call не вызывается (перепроба — в max_recovery_tick через Q_MAX_RETRY_SEC).

Секреты берутся из переменных окружения (если заданы), иначе из config.json:
  MAX_TOKEN, FB_BOT_EMAIL, FB_BOT_PASSWORD, FB_BOT_UID,
  FB_SERVICE_ACCOUNT_B64 (base64 JSON service-account Firebase для FCM),
  WEBHOOK_SECRET (обязателен для webhook), MAX_MODE,
  VAPID_PRIVATE (в коде не используется: FCM HTTP v1 подписывает push сам;
               приватный ключ VAPID нужен для импорта пары в Firebase Console)
В файлы репозитория секреты не вносить. Мёртвые FCM-токены: мост помечает их у себя в
taxi_users/<BOT_UID>/fcmDead, а по правилам v9 (fix14/B1) удаляет сам токен taxi_users/<uid>/fcmTokens/<key>
через маркер taxi_users/<BOT_UID>/fcmCleanup/<uid>/<key>=true (маркер снимается сразу после удаления).

Запуск:  python3 max_bridge.py   (Ctrl+C — остановка)
"""
import json, os, sys, time, random, threading, base64, hashlib, hmac, queue, re, math, copy as _copy
import socket, uuid, collections
from http.server import BaseHTTPRequestHandler, HTTPServer, ThreadingHTTPServer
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
MAX_API_HOST = (urllib.parse.urlparse(API_BASE).hostname or "platform-api2.max.ru")
TLS_PROBE_PORT = 443
TLS_PROBE_TIMEOUT = 8.0
try:
    Q_MAX_RETRY_SEC = max(1, int(env("Q_MAX_RETRY_SEC", "300")))   # v156-fix11a2: повтор проверки MAX в деградации
except Exception:
    Q_MAX_RETRY_SEC = 300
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

# =====================================================================================================
# v156-fix12 (C3): единый санитайзер идентификаторов safe_id + защита путей Firebase
# =====================================================================================================
SAFE_ID_MAX = 128                       # максимальная длина id после санитайзера
SAFE_ID_RE = re.compile(r"[^0-9A-Za-z_.\-]")
SAFE_PATH_SEG_RE = re.compile(r"^[0-9A-Za-z_.\-~%]+$")
SAFE_PATH_SEG_MAX = 512                 # RTDB: ключ <= 768 байт; 512 символов безопасного алфавита — с запасом

def safe_id(v, limit=SAFE_ID_MAX):
    """v156-fix12 (C3) / fix13 (A4): единый санитайзер идентификаторов — ТОЧНАЯ семантика safeId в index.html:
    String(v) -> удалить всё вне [0-9A-Za-z_.-] -> обрезать до limit. Без Unicode-нормализации (fix13/A4): fullwidth,
    кириллица и zero-width символы просто вырезаются, НЕ превращаясь в ASCII. None -> ""; не бросает исключений на
    None/bytes/объектах; детерминирована и идемпотентна. Примеры: '../x' -> '..x'; '..%2f' -> '..2f'; '${x}' -> 'x';
    'ａｂｃ' -> ''; '\uff0e\uff0e/' -> ''; 'аbс' -> 'b'. '/' и '..' не могут стать сегментом пути: пути дополнительно
    проверяет fb_path_problem(). Для id из webhook и ключей путей (safe_id_key/_upd_id_ok) точка тоже запрещена:
    RTDB не допускает '.' в ключах, а MAX user/chat id — числовые; сам safe_id '.' сохраняет (как safeId index)."""
    try:
        if v is None:
            return ""
        s = str(v)                      # как String(v): bytes -> "b'...'", объекты -> str(v)
        s = SAFE_ID_RE.sub("", s)
        try:
            lim = int(limit)
        except Exception:
            lim = SAFE_ID_MAX
        if lim <= 0:
            lim = SAFE_ID_MAX
        return s[:lim]
    except Exception:
        return ""

def safe_id_key(v, what="id", limit=SAFE_ID_MAX):
    """C3: строгая проверка id/ключа из БД/состояния -> безопасный id, ТОЛЬКО если он не изменился санитайзером и
    не содержит точку ('.', '..' и любые '.' недопустимы в ключах RTDB/числовых id). Иначе — предупреждение в лог
    (сырое значение не логируется) и "": вызывающий код пропускает операцию (fail-closed; сырой id не попадает в
    пути/логи/сравнения)."""
    try:
        raw = "" if v is None else str(v)
    except Exception:
        raw = ""
    sid = safe_id(v, limit)
    if not sid or sid != raw or "." in sid:
        if raw:
            try:
                log(f"safe_id: {what} вне безопасного алфавита или содержит точку (длина {len(raw)}) — "
                    f"операция пропущена, сырое значение не используется")
            except Exception:
                pass
        return ""
    return sid

def _safe_path_for_log(path):
    """C3: безопасное представление пути Firebase для лога (сырые сегменты не логируются; длина ограничена)."""
    try:
        segs = [safe_id(x, 64) or "?" for x in str(path if path is not None else "").split("/")]
        return ("/".join(segs))[:200]
    except Exception:
        return "?"

def fb_path_problem(path):
    """C3: проверка пути Firebase перед чтением/записью -> "" (ок) или причина отказа (строка).
    Запрещены: пустой путь/пробелы по краям, '?' '#' '\\' и управляющие символы, пустые сегменты, '.' и '..',
    точка в сегменте (ключи RTDB не могут содержать '.'),
    сегменты вне [0-9A-Za-z_.-~%], некорректный/небезопасный percent-encoding (после unquote сегмент обязан быть
    безопасным id без '/' и '..'), глубина > 64. Корень не ограничивается: старые тесты вызывают fb_get('x')/
    fb_get('taxi_rozh/orders'); опасность даёт сегмент, а не имя корня."""
    try:
        raw = "" if path is None else str(path)
    except Exception:
        return "путь не преобразуется в строку"
    if not raw or raw != raw.strip():
        return "пустой путь или пробелы по краям"
    if any(ch in raw for ch in ("?", "#", "\\")) or any(ord(c) < 32 or ord(c) == 127 for c in raw):
        return "запрещённые символы в пути"
    segs = raw.strip("/").split("/")
    if not segs:
        return "пустой путь"
    if len(segs) > 64:
        return "слишком глубокий путь"
    for seg in segs:
        if not seg or seg in (".", "..") or "." in seg:
            return "пустой или служебный сегмент пути"
        if len(seg) > SAFE_PATH_SEG_MAX:
            return "слишком длинный сегмент пути"
        if not SAFE_PATH_SEG_RE.match(seg):
            return "сегмент вне безопасного алфавита"
        dec = urllib.parse.unquote(seg)
        if dec != seg:
            if (dec in (".", "..")) or ("/" in dec) or ("\\" in dec) or safe_id(dec, SAFE_PATH_SEG_MAX) != dec:
                return "percent-кодированный сегмент небезопасен"
        elif "%" in seg:
            return "некорректное percent-кодирование в сегменте"
    return ""

SEND_RETRY = 2          # попыток отправить одному подписчику
SEND_PAUSE = 0.5        # пауза между диалогами (лимит MAX: 2 msg/сек)
SEEN_LIMIT = 200        # сколько последних ключей заказов хранить

# ---- v156-fix11 (AUD-27..30/34/44/45 + lease + ретенция): устойчивость/безопасность ----
FCM_RETRY_SLEEPS = (1, 2)   # AUD-45: 3 попытки; паузы 1 и 2 с (backoff 1-2-4: 4 с после 3-й уже не нужна)
FCM_MAX_ATTEMPTS = 3
FCM_400_RETRY_SLEEP = 0.5   # один повтор 400 «без изменений» (AUD-45: 400 не dead сразу)
FCM_DEAD_CODES = (404, 410)  # только эти HTTP-коды dead сразу
# v156-fix12 (C2): гигиена fcmDead — TTL и период (env Q_FCM_DEAD_TTL_DAYS / Q_FCM_DEAD_CLEANUP_SEC — для тестов/эксплуатации)
FCM_DEAD_TTL_DAYS = 30      # запись fcmDead старше 30 дней — просрочена (удаляется из ST и своего узла бота)
FCM_DEAD_CLEANUP_SEC = 3600  # период гигиены: раз в час в главном цикле main
try:
    _fcm_dead_ttl_env = float(env("Q_FCM_DEAD_TTL_DAYS", ""))
    if _fcm_dead_ttl_env > 0 and math.isfinite(_fcm_dead_ttl_env):
        FCM_DEAD_TTL_DAYS = int(_fcm_dead_ttl_env) if _fcm_dead_ttl_env.is_integer() else _fcm_dead_ttl_env
except Exception:
    pass
try:
    _fcm_dead_cleanup_env = float(env("Q_FCM_DEAD_CLEANUP_SEC", ""))
    if _fcm_dead_cleanup_env > 0 and math.isfinite(_fcm_dead_cleanup_env):
        FCM_DEAD_CLEANUP_SEC = int(_fcm_dead_cleanup_env) if _fcm_dead_cleanup_env.is_integer() else _fcm_dead_cleanup_env
except Exception:
    pass
FCM_DEAD_TTL_SEC = FCM_DEAD_TTL_DAYS * 86400
# v156-fix14 (B1, правила v9): чистка мёртвых fcmTokens по маркеру taxi_users/<BOT_UID>/fcmCleanup/<uid>/<key>=true.
# env Q_FCM_CLEANUP_SEC / Q_FCM_CLEANUP_MAX — для тестов/эксплуатации.
FCM_CLEANUP_SUBDIR = "fcmCleanup"
FCM_CLEANUP_SEC = 3600      # период housekeeping старых маркеров (раз в час в main)
FCM_CLEANUP_MAX = 200       # не более 200 маркеров за прогон
try:
    _fcm_cleanup_sec_env = float(env("Q_FCM_CLEANUP_SEC", ""))
    if _fcm_cleanup_sec_env > 0 and math.isfinite(_fcm_cleanup_sec_env):
        FCM_CLEANUP_SEC = int(_fcm_cleanup_sec_env) if _fcm_cleanup_sec_env.is_integer() else _fcm_cleanup_sec_env
except Exception:
    pass
try:
    _fcm_cleanup_max_env = float(env("Q_FCM_CLEANUP_MAX", ""))
    if _fcm_cleanup_max_env > 0 and math.isfinite(_fcm_cleanup_max_env):
        FCM_CLEANUP_MAX = max(1, int(_fcm_cleanup_max_env))
except Exception:
    pass
# v156-fix13 (A3): часовая чистка taxi_rozh/track (AUD-38 остаток) — TTL/период/лимит/окно активной свежести.
# env Q_TRACK_CLEANUP_TTL_HOURS / Q_TRACK_CLEANUP_SEC / Q_TRACK_CLEANUP_MAX / Q_TRACK_ACTIVE_FRESH_SEC — для тестов/эксплуатации.
def _env_pos_num(name, default):
    """fix13: положительное число из env (часы/секунды/штуки); пусто/мусор/<=0/NaN/inf -> default (int, если целое)."""
    try:
        v = float(env(name, ""))
    except Exception:
        return default
    if not (v > 0) or not math.isfinite(v):
        return default
    return int(v) if v.is_integer() else v

TRACK_CLEANUP_TTL_HOURS = _env_pos_num("Q_TRACK_CLEANUP_TTL_HOURS", 24)   # track старше 24 ч (по created, иначе t) — удаляется
TRACK_CLEANUP_SEC = _env_pos_num("Q_TRACK_CLEANUP_SEC", 3600)            # период чистки: раз в час в main
TRACK_CLEANUP_MAX = max(1, int(_env_pos_num("Q_TRACK_CLEANUP_MAX", 200)))  # не более 200 удалений за прогон
TRACK_ACTIVE_FRESH_SEC = _env_pos_num("Q_TRACK_ACTIVE_FRESH_SEC", 300)   # активная запись (acc/way/nogps) с t<=5 мин — не трогаем
TRACK_CLEANUP_ACTIVE_STATES = ("acc", "way", "nogps")
MAX_CALL_ATTEMPTS = 2       # AUD-29/45: 1 повтор только на сетевые/5xx/429; CERTIFICATE_VERIFY_FAILED — без повтора
MAX_NET_PAUSE = 1.0
DELIVERY_ALERT_THROTTLE_SEC = 60   # AUD-45: тревога «полный сбой доставки» не чаще раза в 60 с на (заказ, тип, канал)
WEBHOOK_MAX_BODY = 512 * 1024      # AUD-30: тело webhook <= 512 КБ (было 2 МБ)
try:
    WEBHOOK_RATE_LIMIT = int(env("WEBHOOK_RATE_LIMIT", "30"))
except Exception:
    WEBHOOK_RATE_LIMIT = 30
try:
    WEBHOOK_RATE_WINDOW = float(env("WEBHOOK_RATE_WINDOW", "60"))
except Exception:
    WEBHOOK_RATE_WINDOW = 60.0
WEBHOOK_SOCK_TIMEOUT = 10.0        # AUD-30: socket timeout на соединение (медленный POST не держит поток вечно)
WEBHOOK_RATE_MAX_IPS = 4096
# v156-fix12 (C1): лимит одновременных webhook-запросов (env Q_WEBHOOK_WORKERS_MAX; деф. 8, мин 1, макс 64; мусор -> 8)
WEBHOOK_WORKERS_DEFAULT = 8
WEBHOOK_WORKERS_HARD_MAX = 64

def _parse_webhook_workers(v):
    """C1: разбор Q_WEBHOOK_WORKERS_MAX: int, дефолт 8; <1 -> 1; >64 -> 64; не число/мусор -> 8."""
    try:
        n = int(str(v).strip())
    except Exception:
        return WEBHOOK_WORKERS_DEFAULT
    if n < 1:
        return 1
    if n > WEBHOOK_WORKERS_HARD_MAX:
        return WEBHOOK_WORKERS_HARD_MAX
    return n

WEBHOOK_WORKERS_MAX = _parse_webhook_workers(env("Q_WEBHOOK_WORKERS_MAX", str(WEBHOOK_WORKERS_DEFAULT)))
WEBHOOK_OVERLOAD_LOG_SEC = 10      # C1: троттлинг лога «webhook 503: перегрузка …» (не чаще раза в 10 с)
WEBHOOK_BAD_RELEASE_LOG_SEC = 10   # fix13/A1: троттлинг предупреждения о повторном/чужом release permit
HINT_THROTTLE_SEC = 60             # AUD-27: ответ-инструкция на чат не чаще раза в 60 с
try:
    Q_CACHE_TTL_SEC = float(env("Q_CACHE_TTL_SEC", "7"))   # AUD-34: TTL кэша taxi_users/drivers/drv (0 = выключен)
except Exception:
    Q_CACHE_TTL_SEC = 7.0
# Q_USERS_SPLIT=1 (opt-in): снимок taxi_users = shallow-ключи + профили по одному, БЕЗ bot-узла. Нужен, чтобы
# тяжёлый taxi_users/<BOT_UID>/archive (ретенция; fix14/B1: отдельный узел v9) не попадал в каждое полное чтение taxi_users (TTL 7 с).
# По умолчанию 0 — один GET taxi_users (как в задании); включать после решения Павла (см. отчёт/риски fix11).
Q_USERS_SPLIT = str(env("Q_USERS_SPLIT", "0")).strip().lower() in ("1", "true", "yes", "on")
try:
    Q_RETENTION_DAYS = float(env("Q_RETENTION_DAYS", "14"))  # AUD-34: ретенция done/dec старше N дней (0 = выключена)
except Exception:
    Q_RETENTION_DAYS = 14.0
Q_RETENTION_MAX = 20               # AUD-34: не более 20 переносов в архив за цикл
Q_LEASE = str(env("Q_LEASE", "1")).strip().lower() not in ("0", "false", "off", "no", "нет")  # мульти-инстанс lease
try:
    LEASE_TTL_MS = int(env("Q_LEASE_TTL_MS", "30000"))   # TTL аренды 30 с (heartbeat — раз в цикл)
except Exception:
    LEASE_TTL_MS = 30000
INSTANCE_ID = str(env("RENDER_INSTANCE_ID", "") or "").strip() or ("inst-" + uuid.uuid4().hex[:12])
ARCHIVE_SUBDIR = "archive"         # v156-fix14 (B1, v9): taxi_users/<BOT_UID>/archive/<orderKey> (старый maxState/archive не пишется)
LEASE_SUBDIR = "lease"             # v156-fix14 (B1, v9): taxi_users/<BOT_UID>/lease             (старый maxState/lease не пишется)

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

# ---------------- v156-fix11 (AUD-34/44): инвентарь чтения, ETag для orders, TTL-кэш ----------------
_READ_CATS = ("orders", "order", "users", "drivers", "drv", "settings", "other")
_READ_LOCK = threading.RLock()

def _read_empty():
    return {"get": 0, "bytes": 0, "by_cat": {c: {"get": 0, "bytes": 0} for c in _READ_CATS}}

# READ_STATS: cycle — текущий цикл poll_orders (сбрасывается в начале), last — последний завершённый цикл,
# total — накопленно с запуска. Считаются только реальные HTTP-чтения (fb_get); попадания в TTL-кэш и 304 — без байт.
READ_STATS = {"cycle": _read_empty(), "last": _read_empty(), "total": _read_empty(), "cycles": 0}
_ORDERS_ETAG = {"etag": None, "value": None, "cached": False}

def _read_cat(path):
    p = str(path or "").strip("/")
    if p == "taxi_rozh/orders":
        return "orders"
    if p.startswith("taxi_rozh/orders/"):
        return "order"
    if p == "taxi_users":
        return "users"
    if p.startswith("taxi_users/"):
        seg = p.split("/", 1)[1]
        bu = ""
        try:
            bu = bot_uid()
        except Exception:
            bu = ""
        if "/" not in seg and (not bu or seg != str(bu)):
            return "users"      # профиль водителя taxi_users/<uid> (в т.ч. opt-in split-чтение)
        return "other"          # bot-узел: maxState/lease/archive/fcmDead/fcmCleanup/maxSubs/queueState
    if p == "taxi_rozh/drivers":
        return "drivers"
    if p == "taxi_rozh/drv":
        return "drv"
    if p == "taxi_rozh/settings":
        return "settings"
    return "other"

def _read_note(path, nbytes):
    cat = _read_cat(path)
    n = int(nbytes or 0)
    with _READ_LOCK:
        for d in (READ_STATS["cycle"], READ_STATS["total"]):
            d["get"] += 1
            d["bytes"] += n
            c = d["by_cat"].setdefault(cat, {"get": 0, "bytes": 0})
            c["get"] += 1
            c["bytes"] += n

def _read_stats_format(d):
    parts = []
    for c in _READ_CATS:
        x = (d.get("by_cat") or {}).get(c) or {}
        if x.get("get"):
            parts.append(f"{c} {x['get']}/{x['bytes'] / 1024.0:.1f}КБ")
    return (f"GET={d.get('get', 0)}, {d.get('bytes', 0) / 1024.0:.1f} КБ"
            + (" [" + ", ".join(parts) + "]" if parts else ""))

def read_stats_snapshot():
    """Снимок счётчиков чтения для тестов/диагностики: {cycle, last, total, cycles}."""
    with _READ_LOCK:
        return _copy.deepcopy({"cycle": READ_STATS["cycle"], "last": READ_STATS["last"],
                               "total": READ_STATS["total"], "cycles": READ_STATS["cycles"]})

def read_stats_reset():
    with _READ_LOCK:
        READ_STATS["cycle"] = _read_empty()
        READ_STATS["last"] = _read_empty()
        READ_STATS["total"] = _read_empty()
        READ_STATS["cycles"] = 0

def _read_stats_begin():
    with _READ_LOCK:
        READ_STATS["cycle"] = _read_empty()

def _read_stats_end():
    with _READ_LOCK:
        READ_STATS["last"] = _copy.deepcopy(READ_STATS["cycle"])
        READ_STATS["cycles"] += 1
        tot = READ_STATS["total"]
        cur = READ_STATS["cycle"]
        tot["get"] += cur.get("get", 0)
        tot["bytes"] += cur.get("bytes", 0)
        for c, x in (cur.get("by_cat") or {}).items():
            t = tot["by_cat"].setdefault(c, {"get": 0, "bytes": 0})
            t["get"] += x.get("get", 0)
            t["bytes"] += x.get("bytes", 0)
        line = _read_stats_format(READ_STATS["last"])
    try:
        log("Чтение: " + line)
    except Exception:
        pass

# TTL-кэш тяжёлых узлов: taxi_users / taxi_rozh/drivers / taxi_rozh/drv (AUD-34).
# Внутри одного цикла poll_orders — единый снимок (даже при Q_CACHE_TTL_SEC=0); между циклами — TTL (по умолчанию 7 с).
# Ошибка чтения не подменяется устаревшим кэшем: FbError пробрасывается, вызывающий код решает (fail-closed).
_READ_CACHE = {}
_CACHE_LOCK = threading.RLock()
_CYCLE = {"id": 0, "active": False}

def _cache_now():
    return time.time()

def cache_begin_cycle():
    with _CACHE_LOCK:
        _CYCLE["id"] += 1
        _CYCLE["active"] = True

def cache_end_cycle():
    with _CACHE_LOCK:
        _CYCLE["active"] = False

def invalidate_read_cache(*paths):
    """Сброс TTL-кэша: без аргументов — весь; с путями — указанные узлы. Вызывается после записей моста в taxi_rozh/drv."""
    with _CACHE_LOCK:
        if not paths:
            _READ_CACHE.clear()
        else:
            for p in paths:
                _READ_CACHE.pop(str(p), None)

def read_cache_get(path):
    """Чтение taxi_users/taxi_rozh/drivers/taxi_rozh/drv через TTL-кэш (см. AUD-34). FbError — как у fb_get."""
    ttl = Q_CACHE_TTL_SEC
    now = _cache_now()
    with _CACHE_LOCK:
        ent = _READ_CACHE.get(path)
        if ent is not None:
            if _CYCLE["active"] and ent.get("cycle") == _CYCLE["id"]:
                return _copy.deepcopy(ent["v"])
            if ttl > 0 and (now - ent.get("t", 0)) < ttl:
                return _copy.deepcopy(ent["v"])
    # Q_USERS_SPLIT=1: taxi_users собираем из shallow-ключей и профилей (без bot-узла с архивом). FbError пробрасываем.
    v = _load_users_split() if (path == "taxi_users" and Q_USERS_SPLIT) else fb_get(path)
    with _CACHE_LOCK:
        _READ_CACHE[path] = {"t": now, "v": _copy.deepcopy(v), "cycle": _CYCLE["id"] if _CYCLE["active"] else None}
    return _copy.deepcopy(v)

def _fb_http_read(path, etag=False, if_none_match=None, extra_query=""):
    """Одно HTTP-чтение RTDB -> (text, nbytes, etag_header, status). 304 -> ("", 0, None, 304).
    Для orders (etag=True) шлём X-Firebase-ETag: true и If-None-Match — Firebase REST отвечает 304 без тела."""
    prob = fb_path_problem(path)   # v156-fix12 (C3): путь с '..'/небезопасным сегментом — отклоняем ДО сети
    if prob:
        log(f"fb_get: небезопасный путь ({prob}) — чтение отклонено: {_safe_path_for_log(path)}")
        raise FbError(f"fb_get: небезопасный путь ({prob})")
    try:
        url = f"{DB_URL}/{path.lstrip('/')}.json?auth={fb_idtoken()}{extra_query}"
    except Exception as e:
        log(f"fb_get {path}: {e!r}")
        raise FbError(f"fb_get {path}: {e!r}")
    headers = {}
    if etag:
        headers["X-Firebase-ETag"] = "true"
        if if_none_match:
            headers["If-None-Match"] = if_none_match
    req = urllib.request.Request(url, headers=headers)
    try:
        resp = urllib.request.urlopen(req, timeout=25, context=_SSL_CTX)
    except urllib.error.HTTPError as e:
        if etag and e.code == 304:
            return "", 0, None, 304
        try:
            eb = e.read()[:150]
        except Exception:
            eb = b""
        log(f"fb_get {path}: HTTP {e.code} {eb}")
        raise FbError(f"fb_get {path}: HTTP {e.code}")
    except Exception as e:
        log(f"fb_get {path}: {e!r}")
        raise FbError(f"fb_get {path}: {e!r}")
    try:
        data = resp.read()
    except Exception as e:
        log(f"fb_get {path}: {e!r}")
        raise FbError(f"fb_get {path}: {e!r}")
    et_hdr = None
    try:
        hdrs = getattr(resp, "headers", None)
        if hdrs is not None:
            et_hdr = hdrs.get("ETag") or hdrs.get("etag")
    except Exception:
        et_hdr = None
    return data.decode("utf-8", "replace"), len(data), et_hdr, 200

def fb_get(path):
    """Читает узел RTDB. None — только пустой узел (HTTP 200 null/{}); при ошибке чтения бросает FbError.
    v156-fix11 (AUD-34): для taxi_rozh/orders — инкрементально через Firebase ETag: X-Firebase-ETag: true +
    If-None-Match; 304 (не изменилось) -> возвращаем кэш, байты не читаются (0); 200 -> обновляем кэш.
    Сигнатура fb_get(path) сохранена; тесты, подменяющие fb_get целиком, работают по-старому."""
    p = str(path)
    etag_mode = (p.strip("/") == "taxi_rozh/orders")
    cached_etag = None
    if etag_mode:
        with _READ_LOCK:
            if _ORDERS_ETAG.get("cached") and _ORDERS_ETAG.get("etag"):
                cached_etag = _ORDERS_ETAG["etag"]
    raw, nbytes, et_hdr, status = _fb_http_read(p, etag=etag_mode, if_none_match=cached_etag)
    if etag_mode and status == 304 and cached_etag:
        with _READ_LOCK:
            v = _copy.deepcopy(_ORDERS_ETAG.get("value"))
        _read_note(p, 0)
        return v
    _read_note(p, nbytes)
    raw = raw.strip()
    if raw in ("", "null", "{}"):
        v = None
    else:
        try:
            v = json.loads(raw)
        except Exception as e:
            log(f"fb_get {path}: bad json {e!r}")
            raise FbError(f"fb_get {path}: bad json {e!r}")
    if etag_mode and status == 200 and et_hdr:
        with _READ_LOCK:
            _ORDERS_ETAG.update(etag=et_hdr, value=_copy.deepcopy(v), cached=True)
    return v

def _load_users_split():
    """Opt-in Q_USERS_SPLIT=1: снимок taxi_users без bot-узла. GET taxi_users?shallow=true (ключи) + по одному
    taxi_users/<uid> (профили). Тяжёлый taxi_users/<BOT_UID>/archive (ретенция; fix14/B1) не читается.
    Возвращает dict профилей (как полный taxi_users, но без BOT). FbError пробрасывает (кэш не подменяем)."""
    raw, nbytes, _et, _st = _fb_http_read("taxi_users", extra_query="&shallow=true")
    _read_note("taxi_users", nbytes)
    raw = raw.strip()
    keys = []
    if raw not in ("", "null", "{}"):
        try:
            j = json.loads(raw)
        except Exception as e:
            log(f"taxi_users(shallow): bad json {e!r}")
            raise FbError(f"taxi_users(shallow): bad json {e!r}")
        if isinstance(j, dict):
            keys = [str(k) for k in j.keys()]
    bu = ""
    try:
        bu = safe_id_key(bot_uid(), "BOT_UID")
    except Exception:
        bu = ""
    out = {}
    for k in keys:
        if not k or (bu and k == str(bu)):
            continue
        ks = safe_id_key(k, "ключ taxi_users")   # C3: профиль с ключом вне безопасного алфавита не читаем
        if not ks:
            continue
        v = fb_get(f"taxi_users/{ks}")
        if isinstance(v, dict):
            out[ks] = v
    return out

def _fb_write(method, path, obj):
    prob = fb_path_problem(path)   # v156-fix12 (C3): запись по небезопасному пути не выполняется (fail-closed)
    if prob:
        log(f"fb_{str(method).lower()}: небезопасный путь ({prob}) — запись отклонена: {_safe_path_for_log(path)}")
        return False
    try:
        url = f"{DB_URL}/{path.lstrip('/')}.json?auth={fb_idtoken()}"
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(url, data=data, method=method,
                                     headers={"Content-Type": "application/json"})
        urllib.request.urlopen(req, timeout=25, context=_SSL_CTX).read()
        if str(path).startswith("taxi_rozh/drv/"):
            invalidate_read_cache("taxi_rozh/drv")   # AUD-34: копии/rej изменились — снимок drv больше не актуален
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
        uid = safe_id_key(bot_uid(), "BOT_UID")   # C3: BOT_UID из env/входа — только безопасный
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
    try:
        uid = safe_id_key(bot_uid(), "BOT_UID")   # C3: BOT_UID из env/входа — только безопасный
    except Exception:
        uid = ""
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
def _is_cert_verify_error(exc):
    """AUD-29: ошибка проверки TLS-сертификата (не сетевой таймаут). Такие запросы НЕ повторяем и проверку не отключаем."""
    if isinstance(exc, _ssl.SSLCertVerificationError):
        return True
    if isinstance(exc, urllib.error.URLError):
        r = exc.reason
        if isinstance(r, _ssl.SSLCertVerificationError):
            return True
        if "CERTIFICATE_VERIFY_FAILED" in repr(r):
            return True
    return "CERTIFICATE_VERIFY_FAILED" in repr(exc)

# ---------------- v156-fix11a2 (C1/C2/C3): пробный выбор CA-бандла для MAX + диагностика цепочки ----------------
# Проверка TLS для MAX всегда включена; небезопасный контекст отсутствует (AUD-29).
# Кандидаты (в порядке проб): системный -> certifi -> SSL_CERT_FILE; к каждому добавляется MAX_TLS_EXTRA_CA (если задан).
# Проба — чистый TCP+TLS handshake на (MAX_API_HOST, 443) БЕЗ HTTP-данных. Сетевые ошибки (timeout/refused) не
# считаются провалом проверки и не перебирают бандлы: используется обычный выбор env SSL_CERT_FILE -> certifi -> системный.
# Если все кандидаты дали TLS-ошибку — деградация (MAX off, цикл жив), один раз выполняется _tls_diag_chain() (CERT_NONE
# ТОЛЬКО для чтения публичной цепочки, без HTTP) и подсказка про MAX_TLS_EXTRA_CA.
_MAX_TLS_LOCK = threading.Lock()
_MAX_TLS_KEYS = ("built", "state", "bundle", "label", "ctx", "extra", "probed", "reason", "candidates",
                 "extra_path", "extra_used", "env_path", "certifi_path", "certifi_available", "probes", "diag")
_MAX_TLS = {}


def _max_tls_blank():
    return {"built": False, "state": "unknown", "bundle": None, "label": None, "ctx": None, "extra": False,
            "probed": False, "reason": "", "candidates": [], "extra_path": None, "extra_used": False,
            "env_path": None, "certifi_path": None, "certifi_available": False, "probes": 0, "diag": []}


def _max_ssl_reset():
    """Сброс кэша/состояния TLS MAX (для тестов и повторной пробы; в штатном цикле не вызывается)."""
    with _MAX_TLS_LOCK:
        _MAX_TLS.clear()
        _MAX_TLS.update(_max_tls_blank())


def _fmt_x509_name(name):
    try:
        out = []
        for rdn in (name or ()):
            for pair in rdn:
                if isinstance(pair, (tuple, list)) and len(pair) == 2:
                    out.append(f"{pair[0]}={pair[1]}")
        return ", ".join(out)
    except Exception:
        return ""


def _tls_cert_to_der(item):
    if isinstance(item, (bytes, bytearray)):
        return bytes(item)
    if isinstance(item, str):
        try:
            return _ssl.PEM_cert_to_DER_cert(item) if "BEGIN CERTIFICATE" in item else item.encode("latin1")
        except Exception:
            return None
    fn = getattr(item, "public_bytes", None)
    if callable(fn):
        args_list = []
        enc_der = getattr(_ssl, "ENCODING_DER", None)
        if enc_der is not None:
            args_list.append((enc_der,))
        args_list.append(())
        for args in args_list:
            try:
                b = fn(*args)
                if isinstance(b, str):
                    b = b.encode("ascii", "ignore")
                if isinstance(b, (bytes, bytearray)):
                    b = bytes(b)
                    if b.startswith(b"-----BEGIN"):
                        b = _ssl.PEM_cert_to_DER_cert(b.decode("ascii", "ignore"))
                    return b
            except Exception:
                continue
    return None


def _tls_cert_info(der):
    """Публичные поля сертификата (subject/issuer/notAfter) из DER; никаких секретов/HTTP."""
    try:
        pem = _ssl.DER_cert_to_PEM_cert(der)
        import tempfile
        fd, path = tempfile.mkstemp(prefix="taxi_tls_", suffix=".pem")
        try:
            try:
                os.write(fd, pem.encode("ascii"))
            finally:
                try:
                    os.close(fd)
                except Exception:
                    pass
            dec = getattr(getattr(_ssl, "_ssl", None), "_test_decode_cert", None)
            if dec is None:
                raise RuntimeError("_test_decode_cert недоступен")
            d = dec(path)
        finally:
            try:
                os.unlink(path)
            except Exception:
                pass
        return {"subject": _fmt_x509_name(d.get("subject")), "issuer": _fmt_x509_name(d.get("issuer")),
                "notAfter": str(d.get("notAfter") or "")}
    except Exception as e:
        return {"subject": "(decode: %s)" % type(e).__name__, "issuer": "(decode: %s)" % type(e).__name__, "notAfter": ""}


def _tls_diag_chain(host=None, port=None, timeout=None):
    """C2: ОДНА диагностика цепочки при полном TLS-провале. Только публичные сертификаты; БЕЗ HTTP-запросов.
    SSLSocket с verify_mode=CERT_NONE используется ИСКЛЮЧИТЕЛЬНО здесь и только для getpeercert/get_unverified_chain;
    никакие данные приложения не отправляются/не читаются. -> список dict subject/issuer/notAfter."""
    host = host or MAX_API_HOST
    port = TLS_PROBE_PORT if port is None else port
    timeout = TLS_PROBE_TIMEOUT if timeout is None else timeout
    sock = None
    ss = None
    infos = []
    try:
        sock = socket.create_connection((host, port), timeout=timeout)
        ctx = _ssl.SSLContext(_ssl.PROTOCOL_TLS_CLIENT)
        ctx.check_hostname = False
        ctx.verify_mode = _ssl.CERT_NONE
        ss = ctx.wrap_socket(sock, server_hostname=host)
        raw = []
        try:
            if hasattr(ss, "get_unverified_chain"):
                ch = ss.get_unverified_chain()
                if ch:
                    raw = list(ch)
        except Exception:
            raw = []
        if not raw:
            try:
                der = ss.getpeercert(binary_form=True)
                if der:
                    raw = [der]
            except Exception:
                raw = []
        for item in raw:
            der = _tls_cert_to_der(item)
            if der:
                infos.append(_tls_cert_info(der))
            else:
                infos.append({"subject": "(не DER)", "issuer": "(не DER)", "notAfter": ""})
        log(f"TLS DIAG: цепочка сервера {len(infos)} сертификатов")
        for i, info in enumerate(infos, 1):
            log(f"TLS DIAG #{i}: subject={info.get('subject', '')}; issuer={info.get('issuer', '')}; "
                f"notAfter={info.get('notAfter', '')}")
        return infos
    except Exception as e:
        log(f"TLS DIAG: не удалось получить цепочку сервера ({type(e).__name__}: {e})")
        return []
    finally:
        try:
            if ss is not None:
                ss.close()
            elif sock is not None:
                sock.close()
        except Exception:
            pass


def _max_tls_probe(ctx, host=None, port=None, timeout=None):
    """C1: чистый TCP+TLS handshake (без HTTP). -> ('ok'|'verify'|'tls'|'net', detail)."""
    host = host or MAX_API_HOST
    port = TLS_PROBE_PORT if port is None else port
    timeout = TLS_PROBE_TIMEOUT if timeout is None else timeout
    if ctx is None:
        return "tls", "нет ssl-контекста"
    sock = None
    ss = None
    try:
        sock = socket.create_connection((host, port), timeout=timeout)
    except Exception as e:
        return "net", f"{type(e).__name__}: {e}"
    try:
        ss = ctx.wrap_socket(sock, server_hostname=host)
        return "ok", ""
    except Exception as e:
        if _is_cert_verify_error(e):
            return "verify", f"{type(e).__name__}: {e}"
        if isinstance(e, _ssl.SSLError):
            return "tls", f"{type(e).__name__}: {e}"
        return "net", f"{type(e).__name__}: {e}"
    finally:
        try:
            if ss is not None:
                ss.close()
            elif sock is not None:
                sock.close()
        except Exception:
            pass


def _max_ssl_make_candidates():
    """Построить кандидатов system -> certifi -> env SSL_CERT_FILE; MAX_TLS_EXTRA_CA добавляется к каждому."""
    extra_raw = str(os.environ.get("MAX_TLS_EXTRA_CA", "") or "").strip()
    extra_path = None
    if extra_raw:
        if os.path.isfile(extra_raw):
            extra_path = extra_raw
        else:
            log(f"TLS: MAX_TLS_EXTRA_CA={extra_raw} не найден — проба без extra CA")
    extra_state = {"path": extra_path, "used": False}
    cands = []

    def _add(kind, label, cafile, ctx):
        if ctx is None:
            return
        used = False
        if extra_state["path"]:
            try:
                ctx.load_verify_locations(cafile=extra_state["path"])
                used = True
                extra_state["used"] = True
            except Exception as e:
                log(f"TLS: MAX_TLS_EXTRA_CA={extra_state['path']} не читается ({type(e).__name__}: {e}) — проба без extra CA")
                extra_state["path"] = None
        disp = label + (" +extra CA" if used else "")
        cands.append({"kind": kind, "label": disp, "ctx": ctx, "cafile": cafile, "extra": used, "probe": None})

    try:
        _add("system", "системный", None, _ssl.create_default_context())
    except Exception as e:
        log(f"TLS: системный CA-бандл недоступен ({type(e).__name__}: {e})")
    certifi_path = None
    try:
        import certifi as _ci
        certifi_path = str(_ci.where())
        if certifi_path and os.path.isfile(certifi_path):
            _add("certifi", "certifi", certifi_path, _ssl.create_default_context(cafile=certifi_path))
        else:
            log(f"TLS: certifi.where()={certifi_path!r} — файл CA не найден")
    except Exception as e:
        if not isinstance(e, ImportError):
            log(f"TLS: certifi недоступен ({type(e).__name__}: {e})")
    env_path = str(os.environ.get("SSL_CERT_FILE", "") or "").strip()
    if env_path:
        if not os.path.isfile(env_path):
            log(f"TLS: SSL_CERT_FILE={env_path} не найден — кандидат пропущен")
        else:
            try:
                _add("env", "SSL_CERT_FILE", env_path, _ssl.create_default_context(cafile=env_path))
            except Exception as e:
                log(f"TLS: SSL_CERT_FILE={env_path} не читается ({type(e).__name__}: {e}) — кандидат пропущен")
    meta = {"extra_path": extra_path, "extra_used": bool(extra_state["used"]), "env_path": env_path,
            "certifi_path": certifi_path, "certifi_available": bool(certifi_path)}
    return cands, meta


def _max_ssl_ensure():
    """C1: пробный выбор бандла MAX один раз (потокобезопасно). Лог: «TLS: выбран бандл = … (проверен пробой на host)»."""
    if _MAX_TLS.get("built"):
        return
    with _MAX_TLS_LOCK:
        if _MAX_TLS.get("built"):
            return
        cands, meta = _max_ssl_make_candidates()
        failed = []
        net_err = None
        chosen = None
        probes = 0
        for cand in cands:
            probes += 1
            st, err = _max_tls_probe(cand["ctx"], MAX_API_HOST)
            cand["probe"] = st
            if st == "ok":
                chosen = cand
                break
            if st == "net":
                net_err = err
                break
            failed.append(cand["label"])
            log(f"TLS: проба {cand['label']}: отклонён ({err})")
        state = "degraded"
        reason = ""
        dg = []
        if chosen is not None:
            state = "ok"
            if failed:
                log(f"TLS: {', '.join(failed)} отклонён, выбран {chosen['label']}")
            log(f"TLS: выбран бандл = {chosen['label']} (проверен пробой на {MAX_API_HOST})")
        elif net_err is not None:
            by_kind = {c["kind"]: c for c in cands}
            for k in ("env", "certifi", "system"):
                if k in by_kind:
                    chosen = by_kind[k]
                    break
            state = "unprobed"
            reason = f"сеть: {net_err}"
            log(f"TLS: проба недоступна (сеть: {net_err}) — выбор без пробы: "
                f"{chosen['label'] if chosen is not None else 'нет контекста'}")
        else:
            state = "degraded"
            reason = "TLS: ни один CA-бандл не прошёл проверку"
            log(f"TLS: проверка не прошла ни с одним бандлом (проб: {probes})")
            try:
                dg = _tls_diag_chain(MAX_API_HOST) or []
            except Exception as e:
                log(f"TLS DIAG: ошибка диагностики ({type(e).__name__}: {e})")
            log("TLS: проверка не прошла ни с одним бандлом; если в цепочке есть промежуточный, от которого нет корня "
                "в бандлах — скачай PEM и задай env MAX_TLS_EXTRA_CA=<путь>")
        if chosen is not None:
            _MAX_TLS.update({"built": True, "state": state, "bundle": chosen["kind"], "label": chosen["label"],
                             "ctx": chosen["ctx"], "extra": bool(chosen.get("extra")), "probed": state == "ok",
                             "reason": reason, "candidates": cands, "probes": probes, "diag": dg,
                             "extra_path": meta["extra_path"], "extra_used": meta["extra_used"],
                             "env_path": meta["env_path"], "certifi_path": meta["certifi_path"],
                             "certifi_available": meta["certifi_available"]})
        else:
            _MAX_TLS.update({"built": True, "state": state, "bundle": None, "label": None, "ctx": None,
                             "extra": False, "probed": False, "reason": reason, "candidates": cands,
                             "probes": probes, "diag": dg, "extra_path": meta["extra_path"],
                             "extra_used": meta["extra_used"], "env_path": meta["env_path"],
                             "certifi_path": meta["certifi_path"], "certifi_available": meta["certifi_available"]})


def _max_tls_refresh():
    """Повторная проба TLS (в деградации, раз в Q_MAX_RETRY_SEC; может подхватить появившийся MAX_TLS_EXTRA_CA)."""
    _max_ssl_reset()
    try:
        _max_ssl_ensure()
    except Exception as e:
        log(f"TLS: повторная проба не удалась ({type(e).__name__}: {e})")
        with _MAX_TLS_LOCK:
            _MAX_TLS.update({"built": True, "state": "degraded", "reason": f"TLS: ошибка пробы ({type(e).__name__})"})
    return _MAX_TLS.get("state") or "degraded"


def _max_ssl_ctx(kind=None):
    """Кэшированный ssl-контекст MAX. kind=None — выбранный; 'system'/'certifi'/'env' — кандидат (для фоллбэка/тестов)."""
    _max_ssl_ensure()
    if kind is None:
        return _MAX_TLS.get("ctx")
    for c in (_MAX_TLS.get("candidates") or []):
        if c.get("kind") == kind:
            return c.get("ctx")
    return None


def _max_ssl_bundle():
    _max_ssl_ensure()
    return _MAX_TLS.get("bundle")


def _max_ssl_label():
    _max_ssl_ensure()
    return _MAX_TLS.get("label")


def _max_ssl_state():
    _max_ssl_ensure()
    return _MAX_TLS.get("state")


def _max_ssl_degraded():
    return _max_ssl_state() == "degraded"


def _max_ssl_reason():
    _max_ssl_ensure()
    return _MAX_TLS.get("reason") or ""


def _max_ssl_certifi_ctx():
    return _max_ssl_ctx("certifi")


# ---------------- v156-fix11a2 (C4): деградация MAX без exit (TLS/сеть), exit только 401/Firebase ----------------
MAX_RUNTIME = {"down": False, "reason": "", "last_try": 0.0, "auth_bad": False, "last_code": None,
               "last_error": "", "last_log": 0.0, "bot": None}


def _max_runtime_reset():
    MAX_RUNTIME.update({"down": False, "reason": "", "last_try": 0.0, "auth_bad": False, "last_code": None,
                        "last_error": "", "last_log": 0.0, "bot": None})


def _max_down_log(reason, force=False):
    now = time.time()
    if (not force) and (now - float(MAX_RUNTIME.get("last_log") or 0)) < 60:
        return
    MAX_RUNTIME["last_log"] = now
    log(f"MAX: недоступен ({reason}) — продолжаю без MAX (FCM/healthz/очередь работают); повтор через {Q_MAX_RETRY_SEC} с")


def _max_mark_down(reason, now=None, force=True):
    MAX_RUNTIME["down"] = True
    MAX_RUNTIME["reason"] = str(reason or "нет ответа")
    MAX_RUNTIME["last_try"] = time.time() if now is None else now
    _max_down_log(MAX_RUNTIME["reason"], force=force)


def _max_mark_up(me, recovered=False):
    was = bool(MAX_RUNTIME.get("down"))
    MAX_RUNTIME["down"] = False
    MAX_RUNTIME["reason"] = ""
    MAX_RUNTIME["auth_bad"] = False
    if isinstance(me, dict):
        MAX_RUNTIME["bot"] = me
    if was or recovered:
        log("MAX: восстановлен")
        if isinstance(me, dict):
            log(f"Бот: {me.get('first_name')} (id={me.get('user_id')}, ник {me.get('username')})")

def _max_tls_runtime_degraded(reason="", now=None):
    """v156-fix13 (A2): runtime verify-ошибка в max_call на рабочем TLS (state=ok) -> TLS state=degraded + MAX off.
    Повторная проба бандлов (_max_tls_refresh) здесь НЕ выполняется: она уйдёт в ближайший max_recovery_tick (не раньше
    Q_MAX_RETRY_SEC от деградации/последней попытки). Если MAX уже down (идёт recovery-окно), last_try не сдвигаем —
    окно перепробы сохраняется. Правила деградации те же, что при стартовом TLS-провале (без небезопасных контекстов).
    -> True, если состояние TLS переведено в degraded."""
    rsn = str(reason or "TLS: verify-ошибка во время запроса")
    changed = False
    label = "?"
    with _MAX_TLS_LOCK:
        was = str(_MAX_TLS.get("state") or "")
        label = str(_MAX_TLS.get("label") or "?")
        if was != "degraded":
            changed = True
            _MAX_TLS["state"] = "degraded"
            _MAX_TLS["reason"] = rsn
            _MAX_TLS["probed"] = False
    if changed:
        log(f"TLS: runtime verify-ошибка — бандл {label} помечен degraded; MAX off до восстановления, "
            f"повторная проба бандлов через {Q_MAX_RETRY_SEC} с (recovery-tick)")
    if not MAX_RUNTIME.get("down"):
        _max_mark_down(rsn, now=now, force=True)
    else:
        MAX_RUNTIME["reason"] = rsn
    return changed


def max_call(method, path, payload=None, timeout=20):
    """Вызов MAX Bot API. v156-fix11 (AUD-29): TLS-проверка ВСЕГДА включена (unverified отсутствует).
    v156-fix11a2: контекст — _max_ssl_ctx() (пробный выбор system -> certifi -> SSL_CERT_FILE + MAX_TLS_EXTRA_CA).
    CERTIFICATE_VERIFY_FAILED -> точный текст в лог (без токена), None, без повтора с отключённой проверкой.
    Если выбран системный бандл, а certifi-кандидат доступен — один безопасный повтор с certifi (обе с TLS).
    В деградации (MAX_RUNTIME.down) все вызовы кроме /me сразу возвращают None (MAX off); сетевые ошибки — 1 повтор.
    v156-fix13 (A2): финальная runtime verify-ошибка при рабочем TLS (state=ok; после безопасного fallback system→certifi)
    -> TLS state=degraded + MAX_RUNTIME down (MAX off); повторная проба бандлов выполняется НЕ здесь, а в ближайшем
    max_recovery_tick (через Q_MAX_RETRY_SEC): refresh -> проба -> max_me -> up. Сетевые ошибки (не verify) — прежняя
    логика (1 повтор max_call, без TLS-деградации).
    v156-fix14 (B2): деградация строгая — одно условие state != degraded, в т.ч. в system-only (certifi-кандидата нет,
    cctx None, bundle system): verify-ошибка тоже переводит TLS в degraded и MAX в down (подсказка Build Command в логе)."""
    MAX_RUNTIME["last_code"] = None
    MAX_RUNTIME["last_error"] = ""
    _pth = str(path)
    if MAX_RUNTIME.get("down") and not (_pth == "/me" or _pth.startswith("/me?")):
        return None
    body = json.dumps(payload).encode("utf-8") if payload is not None else None
    # long-poll /updates не ретраим (иначе таймаут 28 с × 2 задерживает цикл); повтор — на следующей итерации main
    attempts = 1 if str(path).startswith("/updates") else max(1, int(MAX_CALL_ATTEMPTS))
    for i in range(attempts):
        req = urllib.request.Request(
            API_BASE + path, data=body,
            headers={"Authorization": MAX_TOKEN, "Content-Type": "application/json"},
            method=method)
        ctx = _max_ssl_ctx()
        try:
            return json.loads(urllib.request.urlopen(req, timeout=timeout, context=ctx).read().decode())
        except urllib.error.HTTPError as e:
            MAX_RUNTIME["last_code"] = e.code
            MAX_RUNTIME["last_error"] = f"HTTP {e.code}"
            try:
                eb = e.read()[:200]
            except Exception:
                eb = b""
            log(f"MAX {path}: HTTP {e.code} {eb}")
            return None
        except Exception as e:
            if _is_cert_verify_error(e):
                MAX_RUNTIME["last_error"] = f"TLS: {type(e).__name__}: {e}"
                cctx = _max_ssl_certifi_ctx()
                # Безопасный fallback fix11a: если провалился системный бандл, а certifi-кандидат есть — 1 попытка с certifi.
                # Провал на certifi/env — окончательный (без повтора с отключённой проверкой).
                if cctx is not None and ctx is not cctx and _max_ssl_bundle() == "system":
                    sys_ctx = _max_ssl_ctx("system")
                    if ctx is sys_ctx:
                        log("TLS: системный бандл отклонён, повтор с certifi")
                    else:
                        log(f"TLS: бандл {_max_ssl_bundle()} отклонён, повтор с certifi")
                    log(f"MAX {path}: TLS-сертификат не проверен ({type(e).__name__}: {e}) — пробую certifi-бандл "
                        f"(проверка TLS включена)")
                    try:
                        return json.loads(urllib.request.urlopen(req, timeout=timeout, context=cctx).read().decode())
                    except urllib.error.HTTPError as e2:
                        MAX_RUNTIME["last_code"] = e2.code
                        MAX_RUNTIME["last_error"] = f"HTTP {e2.code}"
                        try:
                            eb2 = e2.read()[:200]
                        except Exception:
                            eb2 = b""
                        log(f"MAX {path}: HTTP {e2.code} {eb2}")
                        return None
                    except Exception as e2:
                        if _is_cert_verify_error(e2):
                            MAX_RUNTIME["last_error"] = f"TLS(certifi): {type(e2).__name__}: {e2}"
                            log(f"MAX {path}: TLS-сертификат не проверен на certifi-бандле ({type(e2).__name__}: {e2}) "
                                f"— запрос отклонён; повтор с отключённой проверкой запрещён")
                            # A2 (fix13): отказ после безопасного fallback system→certifi на рабочем TLS —
                            # деградация: state degraded + MAX off; перепроба бандлов — в ближайшем recovery-tick.
                            _max_tls_runtime_degraded(f"TLS(certifi): {type(e2).__name__}: {e2}")
                        else:
                            log(f"MAX {path}: повтор с certifi не удался ({type(e2).__name__}: {e2})")
                        return None
                log(f"MAX {path}: TLS-сертификат не проверен ({type(e).__name__}: {e}) — запрос отклонён, "
                    f"повтор с отключённой проверкой запрещён; разбираться с CA/цепочкой (вопрос Павлу)")
                if cctx is None and _max_ssl_bundle() == "system":
                    log("TLS: certifi недоступен — проверь Build Command: pip install certifi (или задай MAX_TLS_EXTRA_CA)")
                # A2 (fix13) + B2 (fix14): runtime verify-ошибка при рабочем TLS -> TLS state degraded + MAX off;
                # повторная проба бандлов НЕ здесь, а в ближайшем max_recovery_tick (через Q_MAX_RETRY_SEC). Условие
                # строгое и единственное (в т.ч. system-only: certifi-кандидата нет, cctx None, bundle system):
                # state != degraded -> деградация; подсказка Build Command в логе остаётся.
                if _max_ssl_state() != "degraded":
                    _max_tls_runtime_degraded(f"TLS: {type(e).__name__}: {e} (бандл {_max_ssl_bundle() or '?'})")
                return None
            MAX_RUNTIME["last_error"] = f"{type(e).__name__}: {e}"
            if i + 1 < attempts:
                log(f"MAX {path}: сетевая ошибка ({type(e).__name__}: {e}) — повтор через {MAX_NET_PAUSE:g} с")
                time.sleep(MAX_NET_PAUSE)
                continue
            log(f"MAX {path}: {e!r}")
            return None
    return None


def max_me():
    try:
        r = max_call("GET", "/me")
    except Exception as e:
        MAX_RUNTIME["last_error"] = f"{type(e).__name__}: {e}"
        r = None
    if r is not None:
        MAX_RUNTIME["auth_bad"] = False
        return r
    MAX_RUNTIME["auth_bad"] = (MAX_RUNTIME.get("last_code") == 401)
    return None


def max_startup_check():
    """Один вызов max_me на старте. -> (me|None, fatal). Не выходит из процесса; fatal=True только при HTTP 401."""
    me = max_me()
    if me is not None:
        _max_mark_up(me)
        return me, False
    if MAX_RUNTIME.get("auth_bad") or MAX_RUNTIME.get("last_code") == 401:
        return None, True
    _max_mark_down(MAX_RUNTIME.get("last_error") or "нет ответа", force=True)
    return None, False


def _max_startup_connect():
    """Стартовое решение после TLS-пробы. TLS-провал -> деградация (без max_me и без exit); иначе max_startup_check."""
    if _max_ssl_degraded():
        _max_mark_down(_max_ssl_reason() or "TLS: ни один CA-бандл не прошёл проверку", force=True)
        return None, False
    return max_startup_check()


def max_recovery_tick(now=None):
    """C4: в деградации раз в Q_MAX_RETRY_SEC пробуем восстановить MAX. -> True (восстановлен) | False | 'fatal' (401)."""
    if not MAX_RUNTIME.get("down"):
        return True
    now = time.time() if now is None else now
    if (now - float(MAX_RUNTIME.get("last_try") or 0)) < Q_MAX_RETRY_SEC:
        return False
    MAX_RUNTIME["last_try"] = now
    if _MAX_TLS.get("state") != "ok":
        _max_tls_refresh()
    if _max_ssl_degraded():
        _max_mark_down(_max_ssl_reason() or "TLS: ни один CA-бандл не прошёл проверку", now=now, force=False)
        return False
    me = max_me()
    if me is not None:
        _max_mark_up(me, recovered=True)
        return True
    if MAX_RUNTIME.get("auth_bad") or MAX_RUNTIME.get("last_code") == 401:
        log("MAX: 401 — токен MAX не принят (проверь MAX_TOKEN)")
        return "fatal"
    _max_mark_down(MAX_RUNTIME.get("last_error") or "нет ответа", now=now, force=False)
    return False


def max_updates():
    try:
        marker = int(ST.get("marker") or 0)
    except Exception:
        marker = 0
    if marker:
        return max_call("GET", f"/updates?timeout={UPD_TIMEOUT}&marker={marker}", timeout=UPD_TIMEOUT + 20)
    return max_call("GET", f"/updates?timeout={UPD_TIMEOUT}", timeout=UPD_TIMEOUT + 20)

def max_send(user_id, text):
    """v156-fix12 (C3): user_id в URL — только safe_id (строго: если id изменился бы санитайзером, отправка
    пропускается; сырой id не попадает в URL/логи)."""
    uid = safe_id_key(user_id, "MAX user_id")
    if not uid:
        return None
    return max_call("POST", f"/messages?user_id={uid}", {"text": text, "notify": True})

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

def _valid_drv_uid(taxi_users, uid):
    """AUD-28 (fix11): uid — валидный водитель для MAX-привязки/рассылки: ключ taxi_users, role=='drv',
    status=='ok', не fired. Ручные водители (id m… из taxi_rozh/drivers) в taxi_users отсутствуют -> невалидны.
    Нет снимка taxi_users (ошибка чтения) -> False (fail-closed)."""
    if not isinstance(taxi_users, dict) or uid in (None, ""):
        return False
    u = taxi_users.get(str(uid))
    if not isinstance(u, dict):
        return False
    if str(u.get("role") or "").strip().lower() != "drv":
        return False
    if u.get("fired"):
        return False
    return _drv_status_of(u) == "ok"

def max_link_skip(chats, chat_key, taxi_users, drv_paused=None):
    """AUD-27/28 (fix11): можно ли слать заказ в MAX-чат. FAIL-CLOSED: шлём ТОЛЬКО чатам с валидной привязкой
    владения — chats[chat_key]["uid"] существует в taxi_users, role=='drv', status=='ok', не fired.
    -> (skip: bool, reason: str).
      нет привязки (uid отсутствует)              -> (True, "unbound")
      taxi_users не прочитан (None/не словарь)    -> (True, "no-users")
      uid не найден в taxi_users (ручной m…, удалён, чужой) -> (True, "not-driver")
      role != 'drv' (chief/disp/pending…)         -> (True, "role:<role>"|"role")
      status paused/fired/pending/пусто, fired=true -> (True, <статус>|"no-status"|"fired")
      валидный водитель                            -> (False, "ok")
    Параметр drv_paused оставлен для совместимости сигнатуры и больше НЕ даёт доступа (ручные водители MAX не подключают)."""
    rec = chats.get(chat_key) if isinstance(chats, dict) else None
    target = str(rec.get("uid") or "").strip() if isinstance(rec, dict) else ""
    if not target:
        return True, "unbound"
    if not isinstance(taxi_users, dict):
        return True, "no-users"
    u = taxi_users.get(target)
    if not isinstance(u, dict):
        return True, "not-driver"
    role = str(u.get("role") or "").strip().lower()
    if role != "drv":
        return True, ("role:" + role) if role else "role"
    stt = _drv_status_of(u)
    if stt in DRV_SKIP_STATUS:
        return True, stt
    if u.get("fired"):
        return True, "fired"
    if stt != "ok":
        return True, stt or "no-status"
    return False, "ok"

def _bind_max_link_detail(payload):
    """AUD-28 (fix11): проверка кода /start <payload> для привязки MAX-чата. Принимаем ТОЛЬКО uid водителя:
    ключ taxi_users с role=='drv', status=='ok', не fired. chief/disp/pending/fired/paused/неизвестный/ручной m…
    отклоняются. -> (uid|"", reason_code, detail)."""
    raw_p = str(payload or "").strip()
    p = safe_id(raw_p, 64)   # C3: payload — входящий id; в путь taxi_users/<p> идёт только безопасное значение
    if not p or p != raw_p or not (4 <= len(p) <= 64) or any(not (ch.isalnum() or ch in "_-") for ch in p):
        if raw_p and (not p or p != raw_p):
            log(f"привязка MAX: код вне безопасного алфавита (длина {len(raw_p)}) — отклонён, сырое значение не используется")
        return "", "format", "неверный формат кода"
    try:
        # читаем ТОЛЬКО профиль кандидата (taxi_users/<uid>), а не весь taxi_users: свежее и не тянет bot-узел
        # (maxState/archive/lease) в чтение при каждой попытке привязки
        u = fb_get(f"taxi_users/{p}")
    except FbError as e:
        log(f"привязка MAX: taxi_users не прочитан: {e}")
        return "", "read", "не удалось проверить код (taxi_users не прочитан)"
    if not isinstance(u, dict):
        return "", "unknown", "код не найден в taxi_users (ручные водители MAX не подключают)"
    role = str(u.get("role") or "").strip().lower()
    stt = _drv_status_of(u)
    if role != "drv":
        return "", "role", f"role={role or '—'}"
    if u.get("fired") or stt in DRV_SKIP_STATUS:
        return "", "status", f"status={stt or '—'}"
    if stt != "ok":
        return "", "status", f"status={stt or '—'}"
    return p, "ok", ""

def _bind_max_link(payload):
    """AUD-28 (fix11): uid цели привязки или "" (не распознан/не водитель). См. _bind_max_link_detail."""
    return _bind_max_link_detail(payload)[0]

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
            # v156-fix12 (C3): uid/key из профиля — в возвращаемые кортежи/логи/fcmDead только безопасные значения
            uid_s = safe_id(uid_, 128)
            key_s = safe_id(key, 128)
            if not uid_s or not key_s:
                log(f"push: токен пропущен — uid/ключ fcmTokens пусты после санитайзера (hash {h})")
                continue
            if uid_s != str(uid_) or key_s != str(key):
                log(f"push: uid/ключ токена вне безопасного алфавита — используются безопасные значения (hash {h})")
            seen.add(h)
            res.append((uid_s, key_s, tok, h))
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

FCM_DEAD_EXPLICIT_CODES = ("UNREGISTERED", "INVALID_ARGUMENT")

def _fcm_err_codes(err_text):
    """v156-fix11 (AUD-45): явные коды ошибки FCM. Смотрим error.details[].errorCode/reason, error.errorCode/reason,
    body.errorCode/reason; error.status учитываем только NOT_FOUND/UNREGISTERED. Общий status=INVALID_ARGUMENT —
    НЕ признак мёртвого токена (его даёт и ошибка payload). -> (set кодов, status, message_lower)."""
    codes = set()
    status = ""
    msg = ""
    try:
        j = json.loads(err_text)
    except Exception:
        return codes, status, msg
    if not isinstance(j, dict):
        return codes, status, msg
    err = j.get("error") if isinstance(j.get("error"), dict) else {}
    status = str(err.get("status") or "").upper()
    msg = str(err.get("message") or "").lower()
    for src in (j, err):
        if not isinstance(src, dict):
            continue
        for f in ("reason", "errorCode"):
            v = src.get(f)
            if isinstance(v, str) and v.strip():
                codes.add(v.strip().upper())
    for det in (err.get("details") or []):
        if isinstance(det, dict):
            for f in ("errorCode", "reason"):
                v = det.get(f)
                if isinstance(v, str) and v.strip():
                    codes.add(v.strip().upper())
    if status in ("NOT_FOUND", "UNREGISTERED"):
        codes.add(status)
    return codes, status, msg

def _fcm_dead_from_error(code, err_text):
    """v156-fix11 (AUD-45): dead только 404/410 или ЯВНЫЙ код UNREGISTERED/INVALID_ARGUMENT (details[].errorCode,
    error.errorCode/reason, body.errorCode/reason). Текст «registration token» без кода и общий status=INVALID_ARGUMENT
    dead НЕ делают (fix10 ошибочно терял валидные токены при ошибке payload)."""
    if code in FCM_DEAD_CODES:
        return True
    if code != 400:
        return False
    codes, _st, _msg = _fcm_err_codes(err_text)
    return any(c in FCM_DEAD_EXPLICIT_CODES for c in codes)

def fcm_send(token, title, body, data=None):
    """FCM HTTP v1, data-only (уведомление показывает sw.js). -> {ok, dead, code?, err?, attempts}
    v156-fix11 (AUD-45): 3 попытки с backoff FCM_RETRY_SLEEPS=(1,2) на 5xx/429/сеть; 401 — сброс access_token,
    переполучение и 1 повтор; 400 — один повтор без изменений, dead только при ПОВТОРНОМ 400 с явным кодом;
    404/410 — dead сразу; после исчерпания ретраев 5xx/429/сеть — fail, не dead."""
    at, sa = fcm_access_token()
    if not at or not sa:
        return {"ok": False, "dead": False, "code": 0, "err": "no-service-account", "attempts": 0}
    project = sa.get("project_id") or ""
    if not project:
        return {"ok": False, "dead": False, "code": 0, "err": "no-project-id", "attempts": 0}
    d = {str(k): str(v) for k, v in (data or {}).items()}
    d.setdefault("title", title); d.setdefault("body", body)
    payload = {"message": {"token": token, "data": d,
                           "android": {"priority": "high"},
                           "webpush": {"headers": {"Urgency": "high", "TTL": "600"}}}}
    url = f"https://fcm.googleapis.com/v1/projects/{project}/messages:send"
    attempts = 0
    refreshed = False
    four_retry_used = False
    retry_idx = 0   # сколько ретраев 5xx/429/сети уже сделано (паузы FCM_RETRY_SLEEPS)
    while True:
        attempts += 1
        req = urllib.request.Request(
            url, data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={"Authorization": "Bearer " + at, "Content-Type": "application/json"}, method="POST")
        try:
            urllib.request.urlopen(req, timeout=20, context=_SSL_CTX).read()
            if attempts > 1:
                log(f"FCM: отправка успешна с попытки {attempts} (ретраи)")
            return {"ok": True, "dead": False, "code": 200, "err": "", "attempts": attempts}
        except urllib.error.HTTPError as e:
            try:
                eb = e.read().decode("utf-8", "replace")
            except Exception:
                eb = ""
            code = e.code
            dead = _fcm_dead_from_error(code, eb)
            last = {"ok": False, "dead": bool(dead), "code": code, "err": eb[:300], "attempts": attempts}
            if code == 401 and not refreshed:
                refreshed = True
                _fcm_tok["value"] = None
                nat, nsa = fcm_access_token()
                if nat and nsa:
                    at = nat
                    log("FCM: 401 — access_token сброшен и получен заново, повтор запроса (1 раз)")
                    continue
                log("FCM: 401 — access_token обновить не удалось, повтор невозможен")
                return last
            if code == 400 and not four_retry_used:
                four_retry_used = True
                codes, _st, _msg = _fcm_err_codes(eb)
                log("FCM: 400 — повтор без изменений ("
                    + ("явный код: " + ",".join(sorted(c for c in codes if c in FCM_DEAD_EXPLICIT_CODES)) if dead
                       else "явного кода UNREGISTERED/INVALID_ARGUMENT нет — dead НЕ помечаю")
                    + ")")
                time.sleep(FCM_400_RETRY_SLEEP)
                continue
            if code == 400:
                return last   # dead только если повторный 400 с явным кодом (уже в last)
            if code in (429, 500, 502, 503, 504) and retry_idx < len(FCM_RETRY_SLEEPS):
                delay = FCM_RETRY_SLEEPS[retry_idx]
                retry_idx += 1
                log(f"FCM: HTTP {code} — повтор через {delay} с (попытка {attempts + 1}/{FCM_MAX_ATTEMPTS})")
                time.sleep(delay)
                continue
            return last
        except Exception as e:
            last = {"ok": False, "dead": False, "code": 0, "err": repr(e)[:300], "attempts": attempts}
            if retry_idx < len(FCM_RETRY_SLEEPS):
                delay = FCM_RETRY_SLEEPS[retry_idx]
                retry_idx += 1
                log(f"FCM: сетевая ошибка ({type(e).__name__}: {e}) — повтор через {delay} с "
                    f"(попытка {attempts + 1}/{FCM_MAX_ATTEMPTS})")
                time.sleep(delay)
                continue
            return last

def _mark_fcm_dead(uid_, key, h):
    """Неактивный токен (410/UNREGISTERED/INVALID_ARGUMENT): помечаем мёртвым у себя — taxi_users/<BOT_UID>/fcmDead/<hash>
    — и больше на него не шлём. v156-fix14 (B1, правила v9): затем чистка токена по маркеру — маркер
    taxi_users/<BOT_UID>/fcmCleanup/<uid>/<key>=true -> удаление taxi_users/<uid>/fcmTokens/<key> -> маркер снимается
    СРАЗУ (в т.ч. если токена уже нет). Если uid/ключ изменены санитайзером — удаление из профиля пропускается (fail-closed).
    v156-fix12 (C3): hash/uid/key проходят safe_id: небезопасный hash не пишется; uid/key в записи/логе — только
    безопасные значения (сырые не попадают в путь/лог)."""
    h_s = safe_id(h, 64)
    uid_s = safe_id(uid_, 128)
    key_s = safe_id(key, 128)
    if not h_s or h_s != ("" if h is None else str(h)):
        log("push: небезопасный hash fcmDead — запись не выполнена")
        return
    if not uid_s or not key_s:
        log(f"push: fcmDead {h_s}: uid/ключ токена пусты после санитайзера — запись не выполнена")
        return
    raw_uid = "" if uid_ is None else str(uid_)
    raw_key = "" if key is None else str(key)
    if uid_s != raw_uid or key_s != raw_key:
        log(f"push: fcmDead {h_s}: uid/ключ токена вне безопасного алфавита — сохранены безопасные значения")
    rec = {"uid": uid_s, "key": key_s, "t": int(time.time())}
    dead = ST.get("fcmDead")
    if not isinstance(dead, dict):
        dead = {}
    dead[h_s] = rec
    ST["fcmDead"] = dead
    bu = safe_id_key(bot_uid(), "BOT_UID")
    if bu:
        fb_put(f"taxi_users/{bu}/fcmDead/{h_s}", rec)
        if uid_s == raw_uid and key_s == raw_key:
            cr = fcm_cleanup_token(uid_s, key_s, bu=bu)
            if cr.get("ok") and cr.get("marker_removed"):
                log(f"push: токен {uid_s}/{key_s} неактивен — помечен мёртвым (fcmDead); удалён из профиля (fcmCleanup, маркер снят)")
                return
            if cr.get("ok"):
                log(f"push: токен {uid_s}/{key_s} неактивен — помечен мёртвым (fcmDead); удалён из профиля, маркер снят не сразу (подчистит housekeeping)")
                return
            log(f"push: токен {uid_s}/{key_s} неактивен — помечен мёртвым (fcmDead); удаление из профиля не выполнено ({cr.get('why') or '?'}, fail-closed)")
            return
        log(f"push: токен {uid_s}/{key_s} неактивен — помечен мёртвым (fcmDead); uid/ключ изменены санитайзером — удаление из профиля пропущено (fail-closed)")
        return
    log(f"push: токен {uid_s}/{key_s} неактивен — помечен мёртвым (fcmDead); BOT_UID неизвестен — удаление из профиля пропущено (fail-closed)")


# ---- v156-fix14 (B1, правила v9): чистка мёртвых fcmTokens по маркеру fcmCleanup + housekeeping старых маркеров ----
_FCM_CLEANUP_HK = {"t": 0.0, "runs": 0, "last_markers": 0, "last_cleaned": 0, "last_removed_markers": 0,
                   "last_failed": 0, "last_skipped": 0, "last_left": 0}
_FCM_CLEANUP_HK_LOCK = threading.Lock()


def fcm_cleanup_reset():
    """B1: сброс окна троттлинга/счётчиков fcmCleanup-housekeeping (тесты/диагностика). -> None."""
    with _FCM_CLEANUP_HK_LOCK:
        _FCM_CLEANUP_HK.update(t=0.0, runs=0, last_markers=0, last_cleaned=0, last_removed_markers=0,
                               last_failed=0, last_skipped=0, last_left=0)


def fcm_cleanup_token(uid_, key, marker_present=False, bu=None):
    """B1 (v9): удалить мёртвый токен taxi_users/<uid>/fcmTokens/<key> по маркеру. Порядок строго:
    (1) маркер taxi_users/<BOT_UID>/fcmCleanup/<uid>/<key>=true (если ещё не стоит; marker_present=True — уже стоит);
    (2) удаление токена fb_put(taxi_users/<uid>/fcmTokens/<key>, None) — идемпотентно: если токена уже нет, RTDB
        отвечает успехом (null), и это тоже успех;
    (3) СРАЗУ удаление маркера fb_put(маркер, None) — в т.ч. если токена уже не было. Если удалить токен не удалось —
        маркер остаётся для повтора housekeeping (маркер не живёт дольше чистки).
    uid/key — только safe_id_key (fail-closed); BOT_UID — safe_id_key. -> dict {ok, token, marker_removed, why}."""
    res = {"ok": False, "token": False, "marker_removed": False, "why": ""}
    if bu is None:
        try:
            bu = safe_id_key(bot_uid(), "BOT_UID")
        except Exception:
            bu = ""
    bu = str(bu or "")
    if not bu:
        res["why"] = "no_uid"
        return res
    u_s = safe_id_key(uid_, "uid токена")
    k_s = safe_id_key(key, "ключ токена")
    if not u_s or not k_s:
        res["why"] = "bad_id"
        log("fcmCleanup: небезопасные uid/ключ токена — пропуск (fail-closed)")
        return res
    mpath = f"taxi_users/{bu}/{FCM_CLEANUP_SUBDIR}/{u_s}/{k_s}"
    tpath = f"taxi_users/{u_s}/fcmTokens/{k_s}"
    if not marker_present:
        try:
            mok = bool(fb_put(mpath, True))
        except Exception as e:
            mok = False
            log(f"fcmCleanup: маркер {u_s}/{k_s} не записан ({type(e).__name__}) — токен не трогаю")
        if not mok:
            res["why"] = "marker"
            return res
    try:
        tok_ok = bool(fb_put(tpath, None))
    except Exception as e:
        tok_ok = False
        log(f"fcmCleanup: удаление токена {u_s}/{k_s} не удалось ({type(e).__name__}) — маркер оставлен для повтора")
    res["token"] = tok_ok
    if not tok_ok:
        res["why"] = "token"
        return res
    try:
        mok2 = bool(fb_put(mpath, None))
    except Exception as e:
        mok2 = False
        log(f"fcmCleanup: маркер {u_s}/{k_s} не удалён ({type(e).__name__}) — подчистит housekeeping")
    res["marker_removed"] = mok2
    res["ok"] = True
    res["why"] = "ok" if mok2 else "marker_left"
    return res


def fcm_cleanup_housekeeping(now=None, force=False):
    """B1 (v9): housekeeping старых маркеров fcmCleanup (раз в FCM_CLEANUP_SEC=3600 с; вызывается из main после
    fcm_dead_housekeeping). Читает СВОЙ узел taxi_users/<BOT_UID>/fcmCleanup: для каждого маркера <uid>/<key>
    повторяет чистку — fb_put(taxi_users/<uid>/fcmTokens/<key>, None) (если токен ещё есть; отсутствие — успех) и
    СРАЗУ fb_put(маркер, None). Маркер не должен жить дольше удаления/чистки: при успехе токена маркер снимается;
    если удалить токен не удалось — маркер остаётся до следующего прогона (failed).
    Маркер по правилам v9: true или число; иное значение — протухший маркер: снимается без удаления токена (fail-closed).
    Битые uid/key (safe_id_key) — skipped (сырые ключи не логируются). Cap: не более FCM_CLEANUP_MAX маркеров за прогон
    (остальные left). Троттлинг: повторный вызов раньше FCM_CLEANUP_SEC -> None (ни чтения, ни записи, ни лога); первый
    запуск (t=0) — сразу; force=True/fcm_cleanup_reset() — вне очереди. Пусто/нет узла — сводка в лог НЕ пишется.
    Ошибка чтения (FbError) / нет BOT_UID -> лог одной строкой, без падения, ничего не удаляем (fail-closed).
    Лог одной строкой: `fcmCleanup: housekeeping: маркеров N, очищено токенов C, снято маркеров M, осталось L
    (ошибок F, пропущено S, лимит K, период 3600 с)`. -> dict {markers, cleaned, removed_markers, failed, skipped,
    left[, error]} | None (троттлинг)."""
    try:
        t = time.time() if now is None else float(now)
    except Exception:
        t = time.time()
    with _FCM_CLEANUP_HK_LOCK:
        last = float(_FCM_CLEANUP_HK.get("t") or 0.0)
        if not force and last and 0 <= (t - last) < FCM_CLEANUP_SEC:
            return None
        _FCM_CLEANUP_HK["t"] = t
        _FCM_CLEANUP_HK["runs"] = int(_FCM_CLEANUP_HK.get("runs") or 0) + 1
    def _store(**kw):
        with _FCM_CLEANUP_HK_LOCK:
            _FCM_CLEANUP_HK.update(**kw)
    try:
        bu = safe_id_key(bot_uid(), "BOT_UID")
    except Exception:
        bu = ""
    if not bu:
        log("fcmCleanup: housekeeping: BOT_UID неизвестен — маркеры не читаю и не чищу (fail-closed)")
        _store(last_markers=0, last_cleaned=0, last_removed_markers=0, last_failed=0, last_skipped=0, last_left=0)
        return {"markers": 0, "cleaned": 0, "removed_markers": 0, "failed": 0, "skipped": 0, "left": 0, "error": "no_uid"}
    try:
        raw = fb_get(f"taxi_users/{bu}/{FCM_CLEANUP_SUBDIR}")
    except FbError as e:
        log(f"fcmCleanup: housekeeping: узел не прочитан ({e}) — ничего не удалено (fail-closed)")
        _store(last_markers=0, last_cleaned=0, last_removed_markers=0, last_failed=0, last_skipped=0, last_left=0)
        return {"markers": 0, "cleaned": 0, "removed_markers": 0, "failed": 0, "skipped": 0, "left": 0, "error": "read"}
    if not isinstance(raw, dict) or not raw:
        _store(last_markers=0, last_cleaned=0, last_removed_markers=0, last_failed=0, last_skipped=0, last_left=0)
        return {"markers": 0, "cleaned": 0, "removed_markers": 0, "failed": 0, "skipped": 0, "left": 0}
    cap = max(1, int(FCM_CLEANUP_MAX))
    markers = cleaned = removed_markers = failed = skipped = left = processed = 0
    for uid_raw in sorted(raw.keys(), key=lambda x: str(x)):
        ent = raw.get(uid_raw)
        if not isinstance(ent, dict):
            markers += 1
            skipped += 1
            continue
        u_s = safe_id_key(uid_raw, "uid маркера")
        for key_raw in sorted(ent.keys(), key=lambda x: str(x)):
            markers += 1
            val = ent.get(key_raw)
            k_s = safe_id_key(key_raw, "ключ маркера")
            if not u_s or not k_s:
                skipped += 1
                continue
            if processed >= cap:
                left += 1
                continue
            processed += 1
            mpath = f"taxi_users/{bu}/{FCM_CLEANUP_SUBDIR}/{u_s}/{k_s}"
            valid_val = (val is True) or (isinstance(val, (int, float)) and not isinstance(val, bool))
            if not valid_val:
                try:
                    okm = bool(fb_put(mpath, None))
                except Exception:
                    okm = False
                if okm:
                    removed_markers += 1
                else:
                    failed += 1
                continue
            cr = fcm_cleanup_token(u_s, k_s, marker_present=True, bu=bu)
            if cr.get("ok"):
                cleaned += 1
                if cr.get("marker_removed"):
                    removed_markers += 1
                else:
                    failed += 1
            else:
                failed += 1
    if markers > 0:
        log(f"fcmCleanup: housekeeping: маркеров {markers}, очищено токенов {cleaned}, снято маркеров {removed_markers}, "
            f"осталось {left} (ошибок {failed}, пропущено {skipped}, лимит {cap}, период {FCM_CLEANUP_SEC:g} с)")
    summary = {"markers": markers, "cleaned": cleaned, "removed_markers": removed_markers, "failed": failed,
               "skipped": skipped, "left": left}
    _store(last_markers=markers, last_cleaned=cleaned, last_removed_markers=removed_markers, last_failed=failed,
           last_skipped=skipped, last_left=left)
    return summary

# ---- v156-fix12 (C2): гигиена fcmDead — сводка + удаление просроченных записей раз в FCM_DEAD_CLEANUP_SEC ----
_FCM_DEAD_HK = {"t": 0.0, "runs": 0, "last_total": 0, "last_expired": 0, "last_removed": 0,
                "last_failed": 0, "last_skipped": 0}
_FCM_DEAD_HK_LOCK = threading.Lock()

def fcm_dead_housekeeping_reset():
    """C2: сброс окна троттлинга и счётчиков fcmDead-гигиены (тесты/диагностика). -> None."""
    with _FCM_DEAD_HK_LOCK:
        _FCM_DEAD_HK.update(t=0.0, runs=0, last_total=0, last_expired=0, last_removed=0, last_failed=0,
                            last_skipped=0)

def _fcm_dead_ts(rec):
    """C2: unix-секунды записи fcmDead или None, если даты нет/она нечисловая (такие записи НЕ удаляем)."""
    if not isinstance(rec, dict):
        return None
    t = rec.get("t")
    if isinstance(t, bool) or not isinstance(t, (int, float)):
        return None
    try:
        tf = float(t)
    except Exception:
        return None
    if not math.isfinite(tf):
        return None
    return tf

def fcm_dead_housekeeping(now=None, force=False):
    """v156-fix12 (C2): раз в FCM_DEAD_CLEANUP_SEC (3600 с) — сводка мёртвых FCM-токенов и удаление просроченных
    записей старше FCM_DEAD_TTL_DAYS (30 дн.). Вызывается из главного цикла main (после poll_orders/log_dispatch_status).
    1) Сводка в лог: всего/просрочено/свежих/без даты + удалено/не удалось/пропущено. Значения токенов (и uid/ключи)
       не логируются. При пустом fcmDead строка не пишется (не спамим).
    2) Просроченные (t < now - FCM_DEAD_TTL_SEC): удаляются из ST["fcmDead"] и из СВОЕГО узла бота
       taxi_users/<BOT_UID>/fcmDead/<hash> через fb_put(..., None) (JSON null удаляет узел; правила v8/v9 разрешают
       боту писать только свой fcmDead). Чужие профили taxi_users/<uid>/fcmTokens здесь НЕ трогаются: мёртвые токены
       удаляются сразу при пометке через fcmCleanup (fix14/B1, правила v9) + housekeeping старых маркеров;
       collect_push_tokens и рассылка (send_order_pushes/send_driver_notice) мёртвые токены исключают.
       Запись удаляется из ST ТОЛЬКО после успешного fb_put — ST и Firebase согласованы; при ошибке fb_put или
       отсутствии BOT_UID запись остаётся (fail-closed), лог, повтор через час. Записи без числовой даты (нет t /
       не число / bool / NaN) и не-словари НЕ удаляются (считаются «без даты»). Хэш вне безопасного алфавита
       пропускается (safe_id_key).
    3) Троттлинг: повторный вызов раньше FCM_DEAD_CLEANUP_SEC с прошлого запуска -> None: ни чистки, ни лога, ни
       fb_put. Первый запуск (t=0) — сразу; force=True или fcm_dead_housekeeping_reset() — вне очереди.
    -> dict {"total","expired","fresh","nodate","removed","failed","skipped"} | None (троттлинг)."""
    try:
        t = time.time() if now is None else float(now)
    except Exception:
        t = time.time()
    with _FCM_DEAD_HK_LOCK:
        last = float(_FCM_DEAD_HK.get("t") or 0.0)
        if not force and last and 0 <= (t - last) < FCM_DEAD_CLEANUP_SEC:
            return None
        _FCM_DEAD_HK["t"] = t
        _FCM_DEAD_HK["runs"] = int(_FCM_DEAD_HK.get("runs") or 0) + 1
    dead = ST.get("fcmDead")
    if not isinstance(dead, dict):
        dead = {}
        ST["fcmDead"] = dead
    cut = t - FCM_DEAD_TTL_SEC
    expired = []
    fresh = 0
    nodate = 0
    for h, rec in list(dead.items()):
        ts = _fcm_dead_ts(rec)
        if ts is None:
            nodate += 1
        elif ts < cut:
            expired.append(h)
        else:
            fresh += 1
    total = len(dead)
    removed = 0
    failed = 0
    skipped = 0
    bu = ""
    if expired:
        # BOT_UID спрашиваем только когда есть что удалять: при пустом/свежем fcmDead — ни логина, ни fb_put
        try:
            bu = safe_id_key(bot_uid(), "BOT_UID")
        except Exception:
            bu = ""
        for h in expired:
            hs = safe_id_key(h, "hash fcmDead")
            if not hs:
                skipped += 1
                continue
            ok = False
            if bu:
                try:
                    ok = bool(fb_put(f"taxi_users/{bu}/fcmDead/{hs}", None))
                except Exception as e:
                    ok = False
                    log(f"fcmDead: удаление {hs} не удалось: {type(e).__name__}")
            if ok:
                dead.pop(h, None)
                removed += 1
            else:
                failed += 1
    if removed:
        try:
            save_state_local(ST)   # локальный кэш в тон Firebase (fcmDead в maxState не входит)
        except Exception:
            pass
    if total > 0:
        extra = ""
        if removed:
            extra += f", удалено {removed}"
        if failed:
            extra += f", не удалось {failed}"
        if skipped:
            extra += f", пропущено {skipped}"
        if expired and not bu:
            extra += " (BOT_UID неизвестен — просроченные оставлены, fail-closed)"
        log(f"fcmDead: сводка: всего {total}, просрочено {len(expired)}, свежих {fresh}, без даты {nodate}{extra} "
            f"(TTL {FCM_DEAD_TTL_DAYS:g} дн., период {FCM_DEAD_CLEANUP_SEC:g} с)")
    summary = {"total": total, "expired": len(expired), "fresh": fresh, "nodate": nodate,
               "removed": removed, "failed": failed, "skipped": skipped}
    with _FCM_DEAD_HK_LOCK:
        _FCM_DEAD_HK.update(last_total=total, last_expired=len(expired), last_removed=removed,
                            last_failed=failed, last_skipped=skipped)
    return summary

# ---- v156-fix13 (A3, AUD-38 остаток) + v156-fix14 (B1c, v9): часовая серверная чистка taxi_rozh/track ----
# Удаление — ТОЛЬКО ПО КЛЮЧАМ: fb_put('taxi_rozh/track/<oid>/<key>', None); track/<oid> целиком и track НЕ удаляем
# (DENY и в v8, и в v9: .write есть только на $orderId/$k). v9: у бота явная ветка на удаление $k независимо от
# профиля (только !newData.exists()), поэтому чтение/удаление по ключам проходит и при смене профиля бота; в v8 бот —
# служебный диспетчер disp/status ok. Если запись не удалена (fb_put False/исключение) — запись НЕ считается удалённой
# (fail-closed, ошибок N, повтор в следующем прогоне). TTL 24 ч, fail-closed по времени — без изменений fix13.
_TRACK_HK = {"t": 0.0, "runs": 0, "last_total": 0, "last_eligible": 0, "last_deleted": 0, "last_skipped": 0,
             "last_left": 0, "last_failed": 0}
_TRACK_HK_LOCK = threading.Lock()

def track_cleanup_reset():
    """A3: сброс окна троттлинга/счётчиков track-чистки (тесты/диагностика). -> None."""
    with _TRACK_HK_LOCK:
        _TRACK_HK.update(t=0.0, runs=0, last_total=0, last_eligible=0, last_deleted=0, last_skipped=0,
                         last_left=0, last_failed=0)

def _track_num_ms(v):
    """A3: числовое время записи track (unix-мс) или None: нет/не число/bool/NaN/inf/<=0 -> None (fail-closed)."""
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    try:
        f = float(v)
    except Exception:
        return None
    if not math.isfinite(f) or f <= 0:
        return None
    return int(f)

def _track_clean_key(v, limit=64):
    """A3: безопасный ключ track (oid/key) или "": safe_id без изменения/точки/'..' — без отдельных warning-логов,
    чтобы сводка чистки оставалась одной строкой (битые ключи учитываются в skipped)."""
    try:
        raw = "" if v is None else str(v)
    except Exception:
        return ""
    sid = safe_id(v, limit)
    if not sid or sid != raw or "." in sid:
        return ""
    return sid

def track_cleanup_housekeeping(now=None, force=False):
    """v156-fix13 (A3, AUD-38 остаток): часовая чистка taxi_rozh/track (общий узел; бот = disp/status ok по правилам v8
    имеет .write на track/<oid>/<key>; правила не меняем). Вызывается из main рядом с fcm_dead_housekeeping.
    Кандидат на удаление: запись-словарь track/<oid>/<key> старше TRACK_CLEANUP_TTL_HOURS (24 ч) по created (мс), а если
    created нет/невалиден — по t (мс). Удаление — fb_put("taxi_rozh/track/<oid>/<key>", None) (JSON null); при
    ошибке/исключении fb_put запись НЕ считается удалённой (остаётся, failed++, повтор в следующем прогоне).
    НЕ трогаем «активные свежие»: st ∈ TRACK_CLEANUP_ACTIVE_STATES ('acc','way','nogps') и t валиден и t не старше
    TRACK_ACTIVE_FRESH_SEC (5 мин) — активный заказ не ломаем. Активная запись без валидного t — тоже пропуск
    (нельзя подтвердить свежесть, fail-closed).
    Fail-closed пропуски (skipped): не-словарь (и oid, и запись); oid/key вне безопасного алфавита (safe_id: точка,
    '..', '/'); нет валидного числового времени (ни created, ни t); TTL не истёк; активная свежая.
    Cap: не более TRACK_CLEANUP_MAX (200) удалений за прогон (самые старые первыми); остальные истёкшие остаются
    (left) на следующий час. Ошибка чтения узла (FbError) — лог одной строкой, без падения, ничего не удаляем.
    Троттлинг: повторный вызов раньше TRACK_CLEANUP_SEC (3600 с) -> None (ни чтения, ни удалений, ни лога); первый
    запуск (t=0) — сразу; force=True/track_cleanup_reset() — вне очереди. Пустой track (None/{}) — сводка в лог НЕ
    пишется (окно ставится).
    Лог одной строкой (без сырых ключей/значений): `track: чистка: всего N, удалено D, пропущено S, осталось L
    (кандидатов E, ошибок F, лимит M, TTL 24 ч)`.
    -> dict {total, eligible, deleted, skipped, left, failed[, error]} | None (троттлинг).
    Кэш чтения: taxi_rozh/track НЕ кэшируется (read_cache_get — только taxi_users/drivers/drv), инвалидация не нужна;
    orders-ETag track-чистка не затрагивает."""
    try:
        t = time.time() if now is None else float(now)
    except Exception:
        t = time.time()
    with _TRACK_HK_LOCK:
        last = float(_TRACK_HK.get("t") or 0.0)
        if not force and last and 0 <= (t - last) < TRACK_CLEANUP_SEC:
            return None
        _TRACK_HK["t"] = t
        _TRACK_HK["runs"] = int(_TRACK_HK.get("runs") or 0) + 1
    now_ms = int(round(t * 1000))
    ttl_ms = int(float(TRACK_CLEANUP_TTL_HOURS) * 3600 * 1000)
    fresh_ms = int(float(TRACK_ACTIVE_FRESH_SEC) * 1000)
    try:
        raw = fb_get("taxi_rozh/track")
    except FbError as e:
        log(f"track: чистка: taxi_rozh/track не прочитан ({e}) — ничего не удалено (fail-closed)")
        summary = {"total": 0, "eligible": 0, "deleted": 0, "skipped": 0, "left": 0, "failed": 0, "error": "read"}
        with _TRACK_HK_LOCK:
            _TRACK_HK.update(last_total=0, last_eligible=0, last_deleted=0, last_skipped=0, last_left=0, last_failed=0)
        return summary
    node = raw if isinstance(raw, dict) else {}
    total = 0
    skipped = 0
    eligible = []
    for oid_raw, sub in node.items():
        if not isinstance(sub, dict):
            total += 1
            skipped += 1
            continue
        nsub = len(sub)
        total += nsub
        oid = _track_clean_key(oid_raw)
        if not oid:
            skipped += nsub
            continue
        for key_raw, rec in sub.items():
            key = _track_clean_key(key_raw)
            if not key or not isinstance(rec, dict):
                skipped += 1
                continue
            st = str(rec.get("st") or "")
            t_ms = _track_num_ms(rec.get("t"))
            created_ms = _track_num_ms(rec.get("created"))
            if st in TRACK_CLEANUP_ACTIVE_STATES:
                # активная: свежесть по t; без валидного t — не трогаем (нельзя подтвердить свежесть)
                if t_ms is None or (now_ms - t_ms) <= fresh_ms:
                    skipped += 1
                    continue
            expire_ms = created_ms if created_ms is not None else t_ms
            if expire_ms is None:
                skipped += 1
                continue
            if (now_ms - expire_ms) <= ttl_ms:
                skipped += 1
                continue
            eligible.append((expire_ms, oid, key))
    eligible.sort(key=lambda x: (x[0], x[1], x[2]))
    cap = max(1, int(TRACK_CLEANUP_MAX))
    deleted = 0
    failed = 0
    for expire_ms, oid, key in eligible[:cap]:
        ok = False
        try:
            ok = bool(fb_put(f"taxi_rozh/track/{oid}/{key}", None))
        except Exception:
            ok = False
        if ok:
            deleted += 1
        else:
            failed += 1
    left = len(eligible) - deleted
    if total > 0:
        log(f"track: чистка: всего {total}, удалено {deleted}, пропущено {skipped}, осталось {left} "
            f"(кандидатов {len(eligible)}, ошибок {failed}, лимит {cap}, TTL {TRACK_CLEANUP_TTL_HOURS:g} ч)")
    summary = {"total": total, "eligible": len(eligible), "deleted": deleted, "skipped": skipped,
               "left": left, "failed": failed}
    with _TRACK_HK_LOCK:
        _TRACK_HK.update(last_total=total, last_eligible=len(eligible), last_deleted=deleted,
                         last_skipped=skipped, last_left=left, last_failed=failed)
    return summary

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

_delivery_alert_last = {}

def _delivery_fail_alert(order_key, typ, channel, detail=""):
    """AUD-45: тревожный лог при ПОЛНОМ сбое доставки по каналу (MAX/push) для заказа/типа. Троттлинг 60 с на
    (order, typ, channel) — не спамим каждый цикл. -> True, если строка реально записана."""
    now = time.time()
    key = (str(order_key), str(typ), str(channel))
    last = _delivery_alert_last.get(key)
    if last is not None and (now - last) < DELIVERY_ALERT_THROTTLE_SEC:
        return False
    _delivery_alert_last[key] = now
    if len(_delivery_alert_last) > 2048:
        for k in list(_delivery_alert_last.keys())[:512]:
            _delivery_alert_last.pop(k, None)
    log(f"ТРЕВОГА доставка: заказ {safe_id(order_key, 64)} ({typ}) канал {channel} — не доставлено ни одному получателю"
        + (f" ({detail})" if detail else ""))
    return True

def _send_driver_notice_raw(target, text, typ, order_key, tokens=None, taxi_users=_UNSET):
    """v154-fix2 (T5) + fix11 (AUD-27/28): личное уведомление ТОЛЬКО валидному водителю target (Firebase uid):
    MAX — во все привязанные к нему чаты (chats[chat]["uid"] == target, не muted); FCM push — по его токенам.
    fix11: target обязан быть валидным водителем (taxi_users: role='drv', status='ok', не fired; ручные m… и
    paused/fired/pending/chief/disp — НЕ уведомляем, fail-closed). taxi_users — снимок цикла (если не передан,
    берётся из TTL-кэша; ошибка чтения -> fail-closed). Другим водителям о чужом назначении — ничего. -> (sent, failed).
    sent — сколько каналов доставлено (MAX-чаты + push-токены); failed — временные ошибки доставки."""
    t = safe_id_key(target, "uid водителя")   # C3: uid из заказа/назначения — только безопасный (fail-closed)
    if not t:
        log(f"уведомление (заказ {safe_id(order_key, 64)}): небезопасный uid получателя — не отправляю (fail-closed)")
        return 0, 0
    if taxi_users is _UNSET:
        try:
            taxi_users = read_cache_get("taxi_users")
        except FbError as e:
            log(f"уведомление {t} ({typ}) {order_key}: taxi_users не прочитан ({e}) — не отправляю (fail-closed)")
            return 0, 0
    if not _valid_drv_uid(taxi_users, t):
        log(f"Заказ {order_key}: уведомление {t} ({typ}) не отправлено — получатель не валидный водитель "
            f"(нужен taxi_users role=drv/status=ok, не ручной m…); fail-closed")
        return 0, 0
    chats = ST.get("chats") or {}
    max_sent = 0
    max_targets = 0
    failed = 0
    for chat_id, c in chats.items():
        if not isinstance(c, dict) or c.get("muted"):
            continue
        if str(c.get("uid") or "") != t:
            continue
        max_targets += 1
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
    push_targets = len(toks)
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
    if max_targets and max_sent == 0:
        _delivery_fail_alert(order_key, typ, "MAX", f"чатов {max_targets}, попыток на чат {SEND_RETRY}")
    if push_targets and push_sent == 0:
        _delivery_fail_alert(order_key, typ, "push", f"токенов {push_targets}")
    log(f"Заказ {order_key}: уведомление водителю {t} ({typ}) — доставлено {sent} (MAX {max_sent}, push {push_sent})" + (f", ошибок {failed}" if failed else ""))
    return sent, failed


def send_driver_notice(target, text, typ, order_key, tokens=None, taxi_users=_UNSET):
    """v156-fix10: безопасная обёртка — неожиданная ошибка MAX/push не должна ронять цикл раздачи,
    терять состояние/копии (оффер уже записан) или мешать сохранению queueState. -> (sent, failed)."""
    try:
        return _send_driver_notice_raw(target, text, typ, order_key, tokens=tokens, taxi_users=taxi_users)
    except Exception as e:
        log(f"уведомление {safe_id(target, 64)} ({typ}) {safe_id(order_key, 64)}: ошибка {e!r}")
        return 0, 1


# ---------------- v156: режим раздачи заказов (all | queue), очередь-карусель, обратка, гео-приоритет ----------------
Q_MODE_DEFAULT = "all"
Q_TIMEOUT_DEFAULT = 60
Q_TIMEOUT_MIN = 5
Q_TIMEOUT_MAX = 600
# v156-fix14 (A2): лимит активных заказов на водителя в очереди (taxi_rozh/settings/maxActiveOrdersPerDriver;
# деф. 2, допустимо 1..10; вне диапазона/мусор -> дефолт 2). Синхронно с UI (index.html: maxActiveOrders()).
Q_MAX_ACTIVE_DEFAULT = 2
Q_MAX_ACTIVE_MIN = 1
Q_MAX_ACTIVE_MAX = 10
Q_POS_MAX_AGE_MS = 15 * 60 * 1000   # позиция водителя из live-трека считается актуальной 15 минут
# ---- v156-fix10 (AUD-09/10/23/24/25/26/31/32 + AUD-04 остаточный) ----
try:
    Q_ACTIVE_OFFERS_MAX = max(1, int(env("Q_ACTIVE_OFFERS_MAX", "10")))   # AUD-31: глобальный лимит одновременно раздаваемых заказов (all/queue), деф. 10
except Exception:
    Q_ACTIVE_OFFERS_MAX = 10
Q_ALL_KIND = "all"                 # kind broadcast-предложения «всем сразу»
Q_OFFER_KINDS = ("queue", "forced", "backhaul", "geo")   # queue-режим (не all)
Q_WRITE_RETRY = 3                  # AUD-24/B-6: попыток записи копии/оффера/мастера
Q_COPY_MAX_FUTURE_MS = 120000      # statusT/accT/wayT/onSiteT/track: не дальше cycle_now + 120 с
Q_COPY_MAX_AGE_MS = 24 * 60 * 60 * 1000   # ... и не старше 24 ч (позиция трека — Q_POS_MAX_AGE_MS = 15 мин)
Q_RECENT_CLOSE_MS = 24 * 60 * 60 * 1000   # wait-clamp: недавно закрытые (≤24 ч) без waitSrvAt — обрабатываем; исторические не трогаем
Q_WAIT_FREE_MIN = 5                # fix5: подача бесплатно 5 минут
Q_WAIT_RATE = 10                   # fix5: 10 ₽/минута
Q_WAIT_SEG_MAX_MS = 24 * 60 * 60 * 1000   # AUD-04: клэмп длительности сегмента ожидания 0..24 ч
Q_WAIT_ALERT_RATIO = 0.5           # тревога, если |srv-cli|/max(cli,1) > 0.5
Q_WAIT_ALERT_PATH = "taxi_rozh/orders/_alerts/wait"   # ключи с '_' index игнорирует; master orders пишет бот
# Поля заказа, которые копия обязана повторять из мастера (водитель их менять не может; прогресс/offer не трогаем).
Q_COPY_SYNC_FIELDS = ("id", "phone", "from", "to", "addr", "ot", "dst", "price", "priceManual",
                      "type", "created", "trackKey", "drvId")
# Белый список полей копии (v8: известные поля копии + защищённые; служебные allExcluded/waitSrvAt в копию не пишем).
Q_COPY_KEYS = ("id", "phone", "from", "to", "addr", "ot", "dst", "price", "priceManual", "type", "created",
               "trackKey", "comment", "eta", "eta_min", "status", "statusT", "accT", "wayT", "onSite",
               "onSiteT", "waits", "rejectedBy", "waitFee", "waitMin", "oTotal", "doneT", "onCloseT")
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
    prob = fb_path_problem(path)   # C3: проверяем ДО fb_get, чтобы сырой путь не попал в лог ошибки
    if prob:
        log(f"fb_get: небезопасный путь ({prob}) — чтение пропущено: {_safe_path_for_log(path)}")
        return None
    try:
        return fb_get(path)
    except FbError as e:
        log(f"fb_get {path}: {e}")
        return None


def _q_now_ms():
    return int(time.time() * 1000)


# =====================================================================================================
# v156-fix10: общие хелперы (AUD-24/B-6 проверяемые записи, AUD-25 свежий снимок/B-10 rejectedBy,
# AUD-04 wait-clamp, AUD-09 all-копии, AUD-31 лимит, AUD-32 смены режима)
# =====================================================================================================
def _fb_retry(kind, path, obj, tries=None):
    """Проверяемая запись с повторами (2–3 попытки). kind: 'put'|'patch'. -> bool.
    v156-fix11 (AUD-34): успешная запись в taxi_rozh/drv инвалидирует TTL-кэш drv (копии/rej изменились)."""
    prob = fb_path_problem(path)   # C3: небезопасный путь — без повторов и без сырого пути в логе
    if prob:
        log(f"запись {kind}: небезопасный путь ({prob}) — операция пропущена: {_safe_path_for_log(path)}")
        return False
    fn = fb_put if kind == "put" else fb_patch
    n = max(1, int(tries or Q_WRITE_RETRY))
    for i in range(n):
        try:
            if fn(path, obj):
                if str(path).startswith("taxi_rozh/drv/"):
                    invalidate_read_cache("taxi_rozh/drv")
                return True
        except Exception as e:
            log(f"запись {kind} {path}: исключение {e!r}")
        if i + 1 < n:
            time.sleep(0.05)
    log(f"запись {kind} {path}: не удалась за {n} попыт(ки/ок)")
    return False


def _put_retry(path, obj, tries=None):
    return _fb_retry("put", path, obj, tries)


def _patch_retry(path, obj, tries=None):
    return _fb_retry("patch", path, obj, tries)


def _order_write(order_key, patch, merge_maps=False):
    """v156-fix10/fix11: запись полей master-заказа с учётом RTDB PATCH-merge.
    Списки/карты (waits/rejectedBy/allExcluded) и offer заменяем через PUT подпути: PATCH бы слил старые
    индексы/ключи (например, waits[2] или rejectedBy[u1] остались бы при сокращении). Скаляры — PATCH.
    v156-fix11 (п.8): merge_maps=True — ТОЛЬКО для карт, которые действие лишь ДОБАВЛЯЕТ/удаляет целиком
    (rejectedBy/allExcluded при отказе/исключении): тогда карта уходит в общий PATCH (рекурсивный merge = добавление
    ключей), и действие укладывается в один PATCH (+ отдельный PUT offer, если дескриптор broadcast меняет targets).
    Для карт, которые могут СОКРАЩАТЬСЯ (waits, очистка rejectedBy/allExcluded в _clear_target_rejection, смена
    режимов) — по-прежнему PUT подпути. Полная атомарность multi-map действий (несколько PUT + PATCH не атомарны
    между собой) — план fix12 (multi-location update на корне / транзакции RTDB); границы описаны в отчёте.
    order_key — ключ или полный путь taxi_rozh/orders/<k>. -> bool (все записи успешны)."""
    pth = str(order_key)
    if not pth.startswith("taxi_rozh/orders/"):
        pth = f"taxi_rozh/orders/{pth}"
    # v156-fix12 (C3): master-заказ — ровно taxi_rozh/orders/<key>; ключ с '/' или небезопасными символами
    # (в т.ч. '..') отклоняем ДО любых записей (частичных PUT/PATCH быть не должно)
    segs = pth.strip("/").split("/")
    if len(segs) != 3 or fb_path_problem(pth):
        log(f"запись заказа: небезопасный ключ/путь — операция пропущена: {_safe_path_for_log(pth)}")
        return False
    p = dict(patch) if isinstance(patch, dict) else {}
    # 1) списки/карты — PUT подпути (PATCH бы слил старые индексы/ключи); при сбое — не двигаем остальное.
    #    merge_maps=True: add-only карты/удаление узла целиком оставляем в общем PATCH.
    for f in ("waits", "rejectedBy", "allExcluded"):
        if f in p:
            if merge_maps and f in ("rejectedBy", "allExcluded"):
                continue
            v = p.pop(f)
            vv = v if v else None
            if not _put_retry(f"{pth}/{f}", vv):
                return False
    # 2) offer: 6-ключевой queue-offer кладём в общий PATCH (атомарно с drvId/статусом);
    #    broadcast-дескриптор (targets/excluded/...) — отдельным PUT (PATCH слил бы старые targets-индексы)
    if "offer" in p:
        v = p.pop("offer")
        if isinstance(v, dict):
            if set(v.keys()) <= {"uid", "at", "until", "forced", "kind", "timeout"} and "uid" in v and "kind" in v:
                p["offer"] = v
            else:
                # None-поля (например, syncComment=None) в RTDB PUT не передаём (null = удаление поля)
                vv = {kk: vv2 for kk, vv2 in v.items() if vv2 is not None}
                if not _put_retry(f"{pth}/offer", vv):
                    return False
        elif v is None:
            p["offer"] = None      # PATCH null удаляет узел offer
        else:
            return False
    if p:
        if not _patch_retry(pth, p):
            return False
    return True


def _num_or_none(v):
    """Число из JSON (int/float, не bool; numeric string допускаем для legacy). -> float|None."""
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        try:
            f = float(v)
        except Exception:
            return None
    elif isinstance(v, str):
        s = v.strip()
        if not s:
            return None
        try:
            f = float(s)
        except Exception:
            return None
    else:
        return None
    if not math.isfinite(f):
        return None
    return f


def _int_or_none(v):
    f = _num_or_none(v)
    if f is None:
        return None
    try:
        return int(f)
    except Exception:
        return None


def _sane_client_ts(v, cycle_now, max_age_ms=Q_COPY_MAX_AGE_MS, max_future_ms=Q_COPY_MAX_FUTURE_MS):
    """v156-fix10 (AUD-25/26): разумность клиентского timestamp (statusT/accT/wayT/onSiteT/track t).
    Не число/0/отрицательное/в будущем дальше cycle_now+120с/старше max_age_ms -> None (игнорируем, не пишем)."""
    t = _int_or_none(v)
    if t is None or t <= 0:
        return None
    if t > int(cycle_now) + int(max_future_ms):
        return None
    if max_age_ms is not None and int(cycle_now) - t > int(max_age_ms):
        return None
    return t


def _safe_eta(v):
    """ETA как в index safeEta: null/''/мусор/вне 0..1440 -> None; иначе число."""
    if v is None or v == "":
        return None
    n = _num_or_none(v)
    if n is None or n < 0 or n > 1440:
        return None
    return int(n) if float(n).is_integer() else n


def _offer_copy_6(uid, at, until, forced, kind, timeout):
    """Ровно 6 ключей offer для копии водителя (v8 OFFER_KEYS: uid, at, until, forced, kind, timeout)."""
    return {"uid": str(uid), "at": int(at), "until": int(until), "forced": bool(forced),
            "kind": str(kind), "timeout": int(timeout)}


def _deep(v):
    try:
        return _copy.deepcopy(v)
    except Exception:
        return v


def _order_copy_from_master(master, uid, offer, status_override=None, fresh_new=False):
    """Копия заказа для водителя uid: только известные поля копии (Q_COPY_KEYS), drvId=uid,
    rejectedBy[uid] очищен (B-10), offer — переданный (6 ключей) или отсутствует (offer=None).
    Служебные поля мастера (allExcluded/waitSrvAt/_alerts) в копию не попадают."""
    m = master if isinstance(master, dict) else {}
    cp = {}
    for f in Q_COPY_KEYS:
        if f in m:
            cp[f] = _deep(m.get(f))
    cp["drvId"] = str(uid)
    if fresh_new:
        # новый offer = чистая копия new: старый прогресс/ожидания/ETA из мастера не тащим
        cp["status"] = "new"
        for _f in ("accT", "wayT", "doneT", "onCloseT", "onSite", "onSiteT", "waits", "waitFee", "waitMin",
                   "eta", "eta_min", "statusT"):
            cp.pop(_f, None)
    elif status_override is not None:
        cp["status"] = str(status_override)
    elif "status" not in cp:
        cp["status"] = str(m.get("status") or "new")
    rb = cp.get("rejectedBy")
    if isinstance(rb, dict):
        rb = {k: v for k, v in rb.items() if str(k) != str(uid)}
        if rb:
            cp["rejectedBy"] = rb
        else:
            cp.pop("rejectedBy", None)
    if offer is not None:
        cp["offer"] = _offer_copy_6(offer.get("uid"), offer.get("at"), offer.get("until"),
                                    offer.get("forced"), offer.get("kind"), offer.get("timeout"))
    else:
        cp.pop("offer", None)
    return cp


def _drv_orders_of(drv_raw, uid):
    """orders-узел водителя из снимка taxi_rozh/drv (или None)."""
    if not isinstance(drv_raw, dict):
        return None
    ent = drv_raw.get(str(uid))
    if not isinstance(ent, dict):
        return None
    oo = ent.get("orders")
    return oo if isinstance(oo, dict) else None


def _copy_from_drv_raw(drv_raw, uid, order_key):
    oo = _drv_orders_of(drv_raw, uid)
    if not isinstance(oo, dict):
        return None
    c = oo.get(str(order_key))
    return c if isinstance(c, dict) else None


def _rej_marker_from_drv_raw(drv_raw, uid, order_key):
    """Маркер отказа drv/<uid>/rej/<k> из снимка drv (без часов: важно только наличие/значение)."""
    if not isinstance(drv_raw, dict):
        return None
    ent = drv_raw.get(str(uid))
    if not isinstance(ent, dict):
        return None
    rej = ent.get("rej")
    if not isinstance(rej, dict):
        return None
    v = rej.get(str(order_key))
    if v in (None, "", False, 0):
        return None
    return v


def _rej_ts(raw, cycle_now):
    """Timestamp отказа: числовое значение маркера/rejectedBy, иначе cycle_now (без сравнения с часами)."""
    t = _int_or_none(raw)
    return t if t is not None and t > 0 else int(cycle_now)


def _read_order_fresh(order_key):
    """Свежее чтение master-заказа (AUD-25). -> dict | None (удалён) | _UNSET (ошибка чтения)."""
    try:
        return fb_get(f"taxi_rozh/orders/{order_key}")
    except FbError as e:
        log(f"Заказ {order_key}: свежее чтение не удалось — действие отложено: {e}")
        return _UNSET


def _is_open_order(o):
    return isinstance(o, dict) and str(o.get("status") or "") not in ("done", "dec")


def _active_offer_count(orders, keys):
    """AUD-31: число одновременно раздаваемых заказов = открытые master.offer:
    queue/forced/backhaul/geo (props) + all-broadcast с непустыми targets. -> int"""
    n = 0
    for k in (keys or ()):
        o = orders.get(k) if isinstance(orders, dict) else None
        if not _is_open_order(o):
            continue
        off = o.get("offer")
        if not isinstance(off, dict):
            continue
        if str(off.get("kind") or "") == Q_ALL_KIND:
            tgt = off.get("targets")
            if isinstance(tgt, list) and len([x for x in tgt if x]) > 0:
                n += 1
        elif off.get("uid"):
            n += 1
    return n


def _cleanup_stale_copies(orders, drv_raw):
    """v156-fix10 (AUD-24/25, B-6): чистка driver-копий по снимку drv.
    Держим только: копию текущего/последнего назначения (uid==master.drvId) ИЛИ (при all-broadcast без drvId)
    копии targets. Остальное (фантомы после переназначения/terminal/отказа/снятия) — удаляем.
    -> список удалённых (uid, key)."""
    removed = []
    if not isinstance(drv_raw, dict):
        return removed
    for uid, ent in list(drv_raw.items()):
        u = str(uid)
        if u.startswith("_") or not isinstance(ent, dict):
            continue
        oo = ent.get("orders")
        if not isinstance(oo, dict):
            continue
        for k in list(oo.keys()):
            kk = str(k)
            if kk.startswith("_"):
                continue
            cp = oo.get(k)
            if cp is None:
                continue
            keep = False
            o = orders.get(kk) if isinstance(orders, dict) else None
            if isinstance(o, dict):
                d = str(o.get("drvId") or "")
                off = o.get("offer")
                if d:
                    keep = (u == d)   # текущее/последнее назначение (в т.ч. terminal — история водителя + wait-clamp)
                elif isinstance(off, dict) and str(off.get("kind") or "") == Q_ALL_KIND:
                    tgt = off.get("targets")
                    keep = isinstance(tgt, list) and (u in [str(x) for x in tgt])
            if keep:
                continue
            if _put_retry(f"taxi_rozh/drv/{u}/orders/{kk}", None):
                removed.append((u, kk))
    if removed:
        log("копии: удалены устаревшие/фантомные: " + ", ".join(f"{u}/{k}" for u, k in removed[:20])
            + (f" (+{len(removed) - 20})" if len(removed) > 20 else ""))
    return removed


# ---------------- AUD-04: серверный пересчёт ожиданий (wait-clamp) ----------------
def _wait_segments(o):
    """Сегменты ожидания: o.waits (список или числовой dict из REST) либо fallback fix5 waitEnsure
    (onSiteT + wayT/doneT; для acc end=null). -> (list, fallback_used)"""
    o = o if isinstance(o, dict) else {}
    w = o.get("waits")
    segs = None
    if isinstance(w, (list, tuple)):
        segs = list(w)
    elif isinstance(w, dict):
        try:
            its = sorted(w.items(), key=lambda kv: int(float(kv[0])))
            segs = [v for _, v in its]
        except Exception:
            segs = None
    if segs is not None:
        return segs, False
    on = _num_or_none(o.get("onSiteT"))
    if on is None or on <= 0:
        return [], True
    end = None
    if str(o.get("status") or "") != "acc":
        end = _num_or_none(o.get("wayT"))
        if end is None:
            end = _num_or_none(o.get("doneT"))
    return [{"kind": "pickup", "start": on, "end": end}], True


def wait_clamp_calc(o, close_ms=None, cycle_now=None):
    """v156-fix10 (AUD-04, чистая функция): серверный пересчёт ожиданий по o.waits.
    fix5: подача (pickup) — 5 мин бесплатно, далее 10 ₽/мин; остановка (stop) — с 1-й минуты; ceil оплачиваемых минут;
    сумма сегментов. Клэмп: длительность каждого сегмента 0..24 ч; end null -> close_ms; end<start/мусор -> 0;
    end позже close_ms подрезается до close_ms (ожидание после закрытия не оплачивается).
    -> dict {fee, min, ms, segs, bad, clamped, fallback, close}."""
    o = o if isinstance(o, dict) else {}
    close = _num_or_none(close_ms)
    if close is None or close <= 0:
        close = _num_or_none(cycle_now)
    if close is None or close <= 0:
        close = _q_now_ms()
    close = int(close)
    raw_segs, fallback = _wait_segments(o)
    total_ms = total_min = total_fee = 0
    bad = clamped = segs_out = 0
    for seg in raw_segs:
        if not isinstance(seg, dict):
            bad += 1
            continue
        kind = str(seg.get("kind") or "pickup").strip().lower()
        if kind not in ("pickup", "stop"):
            kind = "pickup"   # неизвестный вид — как подача (есть бесплатные 5 мин; безопаснее для клиента)
        st = _num_or_none(seg.get("start"))
        if st is None or st <= 0:
            bad += 1
            continue
        en_raw = seg.get("end")
        if en_raw is None:
            en = close
        else:
            en = _num_or_none(en_raw)
            if en is None:
                bad += 1
                en = st      # мусорный end -> нулевая длительность
        if en > close:
            en = close       # не оплачиваем ожидание после закрытия/в будущем
            clamped += 1
        dur = en - st
        if dur < 0:
            bad += 1
            dur = 0
        if dur > Q_WAIT_SEG_MAX_MS:
            clamped += 1
            dur = Q_WAIT_SEG_MAX_MS
        dur = int(dur)
        free_ms = Q_WAIT_FREE_MIN * 60000 if kind == "pickup" else 0
        paid = max(0, dur - free_ms)
        mn = (paid + 59999) // 60000 if paid > 0 else 0
        total_ms += dur
        total_min += mn
        total_fee += mn * Q_WAIT_RATE
        segs_out += 1
    return {"fee": int(total_fee), "min": int(total_min), "ms": int(total_ms), "segs": segs_out,
            "bad": int(bad), "clamped": int(clamped), "fallback": bool(fallback), "close": close}


def _wait_close_time(o, st, cycle_now):
    """Время закрытия для wait-clamp: doneT (done) / onCloseT (dec), если разумно; иначе cycle_now."""
    f = "doneT" if st == "done" else "onCloseT"
    # старый doneT у перехода open->done допустим (исторические без перехода отсеиваются в _wait_sweep до вызова)
    t = _sane_client_ts(o.get(f), cycle_now, max_age_ms=None)
    return int(t) if t is not None else int(cycle_now)


def _wait_raise_alert(order_key, o, srv, cli_fee, cli_min, cycle_now):
    """Тревога в taxi_rozh/orders/_alerts/wait/<orderKey> (ключи '_' index игнорирует). Не блокирует цикл."""
    diff = int(srv["fee"]) - int(cli_fee)
    ratio = abs(diff) / max(float(cli_fee), 1.0)
    alert = {"order": str(order_key), "uid": str(o.get("drvId") or ""), "at": int(cycle_now),
             "srvFee": int(srv["fee"]), "srvMin": int(srv["min"]), "cliFee": int(cli_fee), "cliMin": int(cli_min),
             "diff": diff, "ratio": round(ratio, 4), "kind": "wait_mismatch"}
    ok = _put_retry(f"{Q_WAIT_ALERT_PATH}/{order_key}", alert)
    log(f"wait-alert {order_key}: server={srv['fee']}₽/{srv['min']}мин, client={cli_fee}₽/{cli_min}мин, "
        f"diff={diff}₽ (ratio={ratio:.2f})" + ("" if ok else " — НЕ записана (повтор?)"))
    return ok


def _wait_apply_terminal(order_key, o, cycle_now, uid=None):
    """v156-fix10 (AUD-04): пересчитать и зафиксировать waitFee/waitMin terminal-master (done/dec), идемпотентно.
    Не доверяет waitFee/waitMin/waits-хвостам копии: считает wait_clamp_calc; пишет waitSrvAt (master, не в копию).
    Сравнивает серверную сумму с клиентской (master.waitFee до перезаписи): >50% (или cli<=0, srv>0) -> тревога.
    При наличии копии водителя обновляет и её waitFee/waitMin (privileged, без новых полей).
    -> dict результата | None (не terminal/уже обработан/ошибка записи)."""
    if not isinstance(o, dict):
        return None
    st = str(o.get("status") or "")
    if st not in ("done", "dec"):
        return None
    if o.get("waitSrvAt"):
        return None   # уже посчитано ранее — не пересчитываем/не алертим каждый цикл
    close = _wait_close_time(o, st, cycle_now)
    srv = wait_clamp_calc(o, close, cycle_now)
    cli_fee_n = _num_or_none(o.get("waitFee"))
    cli_fee = int(cli_fee_n) if (cli_fee_n is not None and cli_fee_n > 0) else 0
    cli_min_n = _num_or_none(o.get("waitMin"))
    cli_min = int(cli_min_n) if (cli_min_n is not None and cli_min_n > 0) else 0
    patch = {"waitFee": int(srv["fee"]), "waitMin": int(srv["min"]), "waitSrvAt": int(cycle_now)}
    if st == "done" and not o.get("doneT"):
        patch["doneT"] = close
    if st == "dec" and not o.get("onCloseT"):
        patch["onCloseT"] = close
    if not _order_write(f"taxi_rozh/orders/{order_key}", patch):
        log(f"wait-clamp {order_key}: запись waitFee/waitMin не удалась — повтор на следующем цикле")
        return None
    o.update(patch)
    alert = (cli_fee <= 0 and srv["fee"] > 0) or (abs(srv["fee"] - cli_fee) / max(float(cli_fee), 1.0) > Q_WAIT_ALERT_RATIO)
    if alert:
        _wait_raise_alert(order_key, o, srv, cli_fee, cli_min, cycle_now)
    log(f"wait-clamp {order_key}: {st}; waits={srv['segs']}сегм"
        + (" (fallback)" if srv["fallback"] else "") + (f", клэмпов {srv['clamped']}" if srv["clamped"] else "")
        + (f", мусорных {srv['bad']}" if srv["bad"] else "")
        + f" -> waitFee={srv['fee']}₽ waitMin={srv['min']} (client {cli_fee}₽/{cli_min})"
        + (" [ALERT]" if alert else ""))
    # копия водителя (если есть): обновляем waitFee/waitMin для консистентности; новых полей не добавляем
    target = str(uid or o.get("drvId") or "")
    if target:
        cp = _q_get(f"taxi_rozh/drv/{target}/orders/{order_key}")
        if isinstance(cp, dict):
            if cp.get("waitFee") != int(srv["fee"]) or cp.get("waitMin") != int(srv["min"]):
                if not _patch_retry(f"taxi_rozh/drv/{target}/orders/{order_key}",
                                    {"waitFee": int(srv["fee"]), "waitMin": int(srv["min"])}):
                    log(f"wait-clamp {order_key}: копия {target} не обновлена (waitFee/waitMin)")
    return {"srv": srv, "cliFee": cli_fee, "cliMin": cli_min, "alert": bool(alert), "close": close, "patch": patch}


def _wait_sweep(orders, keys, cycle_now, closed_keys=None):
    """wait-clamp по terminal-master: (а) переход open->done/dec в этом цикле (closed_keys) — всегда;
    (б) недавно закрытые (doneT/onCloseT в пределах Q_RECENT_CLOSE_MS) без waitSrvAt — один раз;
    исторические (>24 ч) без перехода и без waitSrvAt не трогаем (AUD-04 + производительность).
    -> список обработанных ключей."""
    done = []
    ck = set(str(x) for x in (closed_keys or ()))
    for k in sorted(keys or ()):
        o = orders.get(k)
        if not isinstance(o, dict):
            continue
        st = str(o.get("status") or "")
        if st not in ("done", "dec") or o.get("waitSrvAt"):
            continue
        kk = str(k)
        if kk not in ck:
            f = "doneT" if st == "done" else "onCloseT"
            ct = _int_or_none(o.get(f))
            if ct is None or ct <= 0:
                continue
            if ct > int(cycle_now) + Q_COPY_MAX_FUTURE_MS:
                continue
            if int(cycle_now) - ct > Q_RECENT_CLOSE_MS:
                continue   # исторический терминал — не пересчитываем/не алертим
        if _wait_apply_terminal(kk, o, cycle_now) is not None:
            done.append(kk)
    return done


def _progress_patch_from_copy(master, copy, uid, cycle_now, include_drv=True):
    """AUD-09/26: patch мастера из копии водителя: только разрешённый прогресс/waits/comment/eta.
    doneT/onCloseT/statusT для terminal ставит мост (cycle_now); waitFee/waitMin/oTotal/offer не берём.
    Нездоровые timestamps/eta игнорируются (лог в warn). -> (patch, warn, cst)"""
    m = master if isinstance(master, dict) else {}
    c = copy if isinstance(copy, dict) else {}
    patch = {}
    if include_drv and uid not in (None, ""):
        patch["drvId"] = str(uid)
    cst = str(c.get("status") or "").strip()
    if cst in ("new", "acc", "way", "done", "dec"):
        patch["status"] = cst
    warn = []
    for f in ("accT", "wayT", "onSiteT"):
        if f in c:
            v = _sane_client_ts(c.get(f), cycle_now)
            if v is not None:
                patch[f] = v
            elif c.get(f) not in (None, ""):
                warn.append(f)
    if "statusT" in c:
        v = _sane_client_ts(c.get("statusT"), cycle_now)
        if v is not None:
            patch["statusT"] = v
        elif c.get("statusT") not in (None, ""):
            warn.append("statusT")
    if c.get("onSite") is True:
        patch["onSite"] = True
    for f in ("eta", "eta_min"):
        if f in c:
            v = _safe_eta(c.get(f))
            if v is not None:
                patch[f] = v
            elif c.get(f) in (None, ""):
                patch[f] = None   # «Без времени» / очистка
            else:
                warn.append(f)
    if "waits" in c:
        w = c.get("waits")
        wl = None
        if isinstance(w, (list, tuple)):
            wl = list(w)
        elif isinstance(w, dict):
            try:
                wl = [w[x] for x in sorted(w.keys(), key=lambda z: int(float(z)))]
            except Exception:
                wl = None
            if wl is not None and not all(isinstance(x, dict) for x in wl):
                wl = None
        if wl is not None and len(wl) <= 100:
            patch["waits"] = _deep(wl)
        elif w is not None:
            warn.append("waits")
    if "comment" in c and isinstance(c.get("comment"), str):
        patch["comment"] = c.get("comment")[:200]
    if cst == "done":
        patch["doneT"] = int(cycle_now)
        patch["statusT"] = int(cycle_now)
    elif cst == "dec":
        patch["onCloseT"] = int(cycle_now)
        patch["statusT"] = int(cycle_now)
    return patch, warn, cst


def _promote_assigned_terminal_copies(orders, keys, drv_raw, cycle_now):
    """v156-fix10 (AUD-04/25): если у НАЗНАЧЕННОГО водителя (master.drvId) копия уже terminal (done/dec),
    а master ещё открыт (диспетчер офлайн) — промоутируем закрытие в master (status, прогресс/waits,
    doneT/onCloseT=cycle_now) и сразу применяем wait-clamp. Свежий master перечитывается; чужой drvId — abort.
    -> список ключей."""
    promoted = []
    if not isinstance(drv_raw, dict):
        return promoted
    for k in sorted(keys or ()):
        o = orders.get(k)
        if not _is_open_order(o):
            continue
        uid = str(o.get("drvId") or "")
        if not uid:
            continue
        cp = _copy_from_drv_raw(drv_raw, uid, k)
        if not isinstance(cp, dict):
            continue
        cst = str(cp.get("status") or "")
        if cst not in ("done", "dec"):
            continue
        fresh = _read_order_fresh(k)
        if fresh is _UNSET:
            continue
        if isinstance(fresh, dict) and not _is_open_order(fresh):
            orders[k] = fresh
            continue
        if not isinstance(fresh, dict):
            continue
        if str(fresh.get("drvId") or "") != uid:
            continue
        patch, warn, cst2 = _progress_patch_from_copy(fresh, cp, uid, cycle_now, include_drv=False)
        if cst2 not in ("done", "dec"):
            continue
        patch["offer"] = None
        if warn:
            log(f"Заказ {k}: копия {uid} terminal — проигнорированы неразумные поля {sorted(set(warn))}")
        if not _order_write(f"taxi_rozh/orders/{k}", patch):
            log(f"Заказ {k}: terminal-копия {uid} не промоутирована (запись не удалась) — повтор на следующем цикле")
            continue
        o2 = dict(fresh)
        o2.update(patch)
        o2.pop("offer", None)
        orders[k] = o2
        promoted.append(k)
        log(f"Заказ {k}: закрытие из копии водителя {uid} ({cst2}) промоутировано в master (doneT/onCloseT=now)")
        _wait_apply_terminal(k, o2, cycle_now, uid)
    return promoted


def _clear_target_rejection(order_key, o, uid, drv_raw, cycle_now, mark_copy=True):
    """v156-fix10 (B-10): при ручном назначении/новом назначении очистить у целевого водителя старые
    rejectedBy[uid], allExcluded[uid] и rej-маркер (master+копия), чтобы старый отказ не сработал мгновенно."""
    if not isinstance(o, dict) or uid in (None, ""):
        return False
    u = str(uid)
    changed = False
    rb = o.get("rejectedBy")
    if isinstance(rb, dict) and u in rb:
        rb2 = {k: v for k, v in rb.items() if str(k) != u}
        if _order_write(f"taxi_rozh/orders/{order_key}", {"rejectedBy": rb2 if rb2 else None}):
            o["rejectedBy"] = rb2
            changed = True
        else:
            log(f"Заказ {order_key}: не удалось очистить старый rejectedBy[{u}] в master")
    ae = o.get("allExcluded")
    if isinstance(ae, dict) and u in ae:
        ae2 = {k: v for k, v in ae.items() if str(k) != u}
        if _order_write(f"taxi_rozh/orders/{order_key}", {"allExcluded": ae2 if ae2 else None}):
            o["allExcluded"] = ae2
            changed = True
    if _put_retry(f"taxi_rozh/drv/{u}/rej/{order_key}", None):
        changed = True
    if mark_copy:
        cp = _copy_from_drv_raw(drv_raw, u, order_key)
        if isinstance(cp, dict):
            rbc = cp.get("rejectedBy")
            if isinstance(rbc, dict) and u in rbc:
                if _put_retry(f"taxi_rozh/drv/{u}/orders/{order_key}/rejectedBy/{u}", None):
                    changed = True
    return changed


def _ensure_manual_copy(order_key, o, uid, drv_raw, cycle_now, offer_none=True, clear_rej=True):
    """v156-fix10 (AUD-09/23/24): ручное назначение (master.drvId=uid в обход offer) — у целевого водителя
    копия остаётся/создаётся; offer из копии убирается; поля заказа синхронизируются; прогресс не трогаем.
    -> bool (копия в порядке)."""
    if not isinstance(o, dict) or uid in (None, ""):
        return False
    u = str(uid)
    path = f"taxi_rozh/drv/{u}/orders/{order_key}"
    cp = _copy_from_drv_raw(drv_raw, u, order_key)
    if isinstance(cp, dict) and str(cp.get("drvId") or "") == u:
        patch = {}
        for f in Q_COPY_SYNC_FIELDS:
            if f == "drvId":
                continue
            if f in o and cp.get(f) != o.get(f):
                patch[f] = _deep(o.get(f))
        if offer_none and cp.get("offer") is not None:
            patch["offer"] = None
        rb_fix = None
        rbc = cp.get("rejectedBy")
        if clear_rej and isinstance(rbc, dict) and u in rbc:
            rb_fix = {k: v for k, v in rbc.items() if str(k) != u}
        if not patch and rb_fix is None:
            return True
        ok = True
        if patch and not _patch_retry(path, patch):
            ok = False
        if rb_fix is not None and not _put_retry(f"{path}/rejectedBy", rb_fix or None):
            ok = False
        if ok:
            return True
        log(f"Заказ {order_key}: копия ручного назначения {u} не обновлена (повтор на следующем цикле)")
        return False
    # копии нет/битая — создаём из master без offer
    fresh = _read_order_fresh(order_key)
    if fresh is _UNSET:
        return False
    src = fresh if isinstance(fresh, dict) else o
    if not _is_open_order(src):
        return False
    cp_new = _order_copy_from_master(src, u, None, status_override=str(src.get("status") or "new"))
    if not _put_retry(path, cp_new):
        log(f"Заказ {order_key}: копия ручного назначения {u} не создана")
        return False
    return True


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
    backhaulOn (деф. True), backhaulPoints (деф. Q_DEFAULT_BACKHAUL_POINTS), backhaulGroups (деф. Q_DEFAULT_BACKHAUL_GROUPS),
    maxActiveOrdersPerDriver (v156-fix14/A2: целое 1..10, деф. 2; bool/мусор/вне диапазона -> дефолт 2)."""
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
    mx = Q_MAX_ACTIVE_DEFAULT
    mx_raw = s.get("maxActiveOrdersPerDriver")
    if mx_raw is not None and not isinstance(mx_raw, (bool, dict, list)):
        try:
            mxf = float(mx_raw)
            if math.isfinite(mxf) and mxf == int(mxf):
                mx = int(mxf)
        except Exception:
            mx = Q_MAX_ACTIVE_DEFAULT
    if mx < Q_MAX_ACTIVE_MIN or mx > Q_MAX_ACTIVE_MAX:
        mx = Q_MAX_ACTIVE_DEFAULT
    bh = s.get("backhaulEnabled", True)
    bh_on = not (bh is False or bh == 0 or (isinstance(bh, str) and bh.strip().lower() in ("false", "0", "off", "no")))
    return {"mode": mode, "timeout": to, "backhaulOn": bh_on, "backhaulPoints": _q_bh_points(s),
            "backhaulGroups": _q_bh_groups(s), "maxActiveOrdersPerDriver": mx}


def read_dispatch_settings():
    """v156-fix10 (AUD-10): строгое чтение режима раздачи.
    FbError / узел отсутствует или пуст / dispatchMode отсутствует или не 'all'/'queue' -> (None, причина, raw):
    цикл раздачи пропускается, очередь/предложения НЕ сбрасываются. Сбрасывать очередь можно только при
    РЕАЛЬНО прочитанном dispatchMode='all'. -> (cfg|None, err|None, raw)"""
    try:
        raw = fb_get("taxi_rozh/settings")
    except FbError as e:
        log(f"Раздача: settings не прочитаны — цикл пропущен (очередь/предложения сохранены): {e}")
        return None, "read", None
    if not isinstance(raw, dict):
        log("Раздача: settings отсутствуют/пусты — цикл пропущен (режим не определён; очередь/предложения сохранены)")
        return None, "missing", raw
    mr = str(raw.get("dispatchMode") or "").strip().lower()
    if mr not in ("all", "queue"):
        log(f"Раздача: dispatchMode не задан/неизвестен ({raw.get('dispatchMode')!r}) — цикл пропущен (очередь/предложения сохранены)")
        return None, "mode", raw
    return queue_settings(raw), None, raw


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
    # v156-fix10 (AUD-10): отсутствие узла/режима больше НЕ трактуется как all — цикл раздачи будет пропущен.
    if not isinstance(raw, dict):
        log("Раздача: dispatchMode=? (settings читаются: ok, узел отсутствует/пуст) — цикл раздачи пропускается")
        return None
    mr = str(raw.get("dispatchMode") or "").strip().lower()
    if mr not in ("all", "queue"):
        log(f"Раздача: dispatchMode=? (settings читаются: ok, в базе={raw.get('dispatchMode')!r} — неизвестно) — цикл раздачи пропускается")
        return None
    cfg = queue_settings(raw)
    cnt = _q_shift_counts()
    sh = (f"на линии {cnt[0]} из {cnt[1]}" if cnt is not None else "на линии ? из ?")
    extra = (f"{sh} · таймаут {cfg['timeout']} с · обратка {'вкл' if cfg['backhaulOn'] else 'выкл'}"
             f" · точек {len(cfg['backhaulPoints'])} · групп {len(cfg['backhaulGroups'])}"
             f" · лимит {cfg.get('maxActiveOrdersPerDriver', Q_MAX_ACTIVE_DEFAULT)} на водителя")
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


def save_qstate(now_ms=None):
    """v156: queueState в Firebase taxi_users/<BOT_UID>/queueState (переживает рестарт) + локальный кэш.
    v156-fix10: updatedAt — из cycle_now (одна точка now на цикл), если передан."""
    q = ST.get("qst")
    if not isinstance(q, dict):
        return False
    q["updatedAt"] = int(now_ms) if now_ms is not None else _q_now_ms()
    uid_ = None
    try:
        uid_ = safe_id_key(bot_uid(), "BOT_UID")   # C3: BOT_UID — только безопасный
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
        # AUD-28 (fix11): в очередь/рассылку — только валидный водитель (role='drv', status='ok', не fired)
        if not (_valid_drv_uid(taxi_users, str(uidv)) or _valid_drv_uid(taxi_users, did)):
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
    """v156-fix5 (P7) + fix11 (AUD-27/28): можно ли слать в MAX-чат по onShift. FAIL-CLOSED:
    чат без привязки uid -> False; taxi_rozh/drv не прочитан (нет me-записей) -> False (onShift не подтверждён);
    привязанный — только если drv/<uid>/me/onShift === true. Привязка/роль/статус проверяются отдельно
    (max_link_skip) до этого вызова."""
    rec = chats.get(chat_key) if isinstance(chats, dict) else None
    target = str(rec.get("uid") or "").strip() if isinstance(rec, dict) else ""
    if not target:
        return False
    if not _q_drv_has_me(drv_raw):
        return False
    return _q_onshift(drv_raw, target)


def _q_filter_push_tokens(tokens, drv_raw):
    """v156-fix5 (P7) + fix11: push-токены только водителям на линии. FAIL-CLOSED: drv не прочитан
    (нет me-записей) -> [] — не шлём push непроверенным/непривязанным."""
    if not _q_drv_has_me(drv_raw):
        return []
    return [t for t in (tokens or []) if _q_onshift(drv_raw, t[0])]


def _q_shift_counts():
    """v156-fix5 (P5): (на линии M, всего ok N) для строки лога «Раздача: …»; None при ошибке чтения."""
    try:
        tu = read_cache_get("taxi_users")
        dr = read_cache_get("taxi_rozh/drivers")
        drv = read_cache_get("taxi_rozh/drv")
    except FbError:
        return None
    drv = drv if _q_drv_has_me(drv) else None
    ok = _q_members(tu, dr, drv, only_shift=False)
    on = _q_members(tu, dr, drv, only_shift=True)
    return (len(on), len(ok))


# =====================================================================================================
# v156-fix11: мульти-инстанс lease (Render может поднять второй инстанс при деплое)
# v156-fix14 (B1, правила v9): lease/archive вынесены из maxState в отдельные листья v9:
#   taxi_users/<BOT_UID>/lease = {id, t (ms), ttl (ms)}; taxi_users/<BOT_UID>/archive/<orderKey> (объект).
# Старые пути maxState/lease и maxState/archive БОЛЬШЕ НЕ ПИШУТСЯ. taxi_rozh/queueState/lease и
# taxi_rozh/orders_archive — DENY. save_state делает PATCH на taxi_users/<BOT_UID> с maxState/maxSubs и НЕ включает
# lease/archive в _fb_state_obj (их не затирает).
# =====================================================================================================
_lease_log = {"t": {}}

def _lease_log_throttled(key, msg, sec=60):
    """Троттлинг логов lease/ретенции (не спамим каждый цикл). -> True, если строка записана."""
    now = time.time()
    last = _lease_log["t"].get(key)
    if last is not None and (now - last) < sec:
        return False
    _lease_log["t"][key] = now
    if len(_lease_log["t"]) > 256:
        _lease_log["t"].clear()
    log(msg)
    return True

def lease_path():
    """Путь узла аренды taxi_users/<BOT_UID>/lease (v156-fix14/B1, правила v9; старый maxState/lease не пишется).
    '' если BOT_UID неизвестен."""
    bu = ""
    try:
        bu = safe_id_key(bot_uid(), "BOT_UID")   # C3: BOT_UID — только безопасный
    except Exception:
        bu = ""
    if not bu:
        return ""
    return f"taxi_users/{bu}/{LEASE_SUBDIR}"

def lease_tick(now_ms=None):
    """Heartbeat/захват lease раз в цикл раздачи. -> True, если этот инстанс владелец и может выполнять poll_orders.
    Q_LEASE=0 (или false/off/no) — аренда отключена, всегда владелец (без чтений/записей).
    Логика: чужой lease жив (now - t < ttl) -> спим (False), ничего не пишем; пусто/просрочен/свой -> PATCH lease
    (id, t, ttl) и read-back для проверки гонки; чужая запись после нашей -> False (fail-closed).
    Ошибка чтения/записи lease -> False (цикл раздачи пропущен; healthz/webhook работают)."""
    if not Q_LEASE:
        return True
    now = int(now_ms if now_ms is not None else _q_now_ms())
    path = lease_path()
    if not path:
        _lease_log_throttled("lease:no-uid", "lease: BOT_UID неизвестен — аренда недоступна, цикл раздачи пропущен (fail-closed)")
        return False
    try:
        cur = fb_get(path)
    except FbError as e:
        _lease_log_throttled("lease:read-err", f"lease: не прочитан ({e}) — цикл раздачи пропущен (fail-closed)")
        return False
    cid = ""
    if isinstance(cur, dict):
        cid = str(cur.get("id") or "")
        ct = _int_or_none(cur.get("t")) or 0
        cttl = _int_or_none(cur.get("ttl")) or LEASE_TTL_MS
        if cid and cid != INSTANCE_ID and (now - ct) < cttl:
            left = max(0, cttl - (now - ct))
            _lease_log_throttled("lease:other:" + cid,
                                 f"lease: активен чужой инстанс {cid} (t={ct}, ttl={cttl} мс, осталось ~{left} мс) — "
                                 f"этот инстанс ({INSTANCE_ID}) цикл раздачи не выполняет; healthz/webhook работают")
            return False
    lease = {"id": INSTANCE_ID, "t": now, "ttl": int(LEASE_TTL_MS)}
    if not _patch_retry(path, lease):
        _lease_log_throttled("lease:write-err", "lease: не удалось записать/продлить аренду — цикл раздачи пропущен (fail-closed)")
        return False
    # read-back: если параллельный инстанс перезаписал lease своим id, этот цикл не выполняем
    try:
        back = fb_get(path)
    except FbError as e:
        _lease_log_throttled("lease:verify-err", f"lease: подтверждение аренды не прочитано ({e}) — цикл пропущен (fail-closed)")
        return False
    if not (isinstance(back, dict) and str(back.get("id") or "") == INSTANCE_ID):
        _lease_log_throttled("lease:lost", f"lease: аренду перехватил другой инстанс ({str((back or {}).get('id') if isinstance(back, dict) else '?')}) — цикл раздачи пропущен")
        return False
    _lease_log_throttled("lease:own", f"lease: аренда у инстанса {INSTANCE_ID} (ttl {LEASE_TTL_MS} мс, heartbeat раз в цикл)")
    return True


# ---------------- v156-fix11: ретенция done/dec старше Q_RETENTION_DAYS -> архив в bot-узле (AUD-34) ----------------
# Правила v8: taxi_rozh/orders_archive — DENY, taxi_users/<BOT_UID>/maxState/archive/<orderKey> — ALLOW. v9 (fix14/B1):
# архив пишется в отдельный узел taxi_users/<BOT_UID>/archive/<orderKey> (объект; старый maxState/archive не пишется).
# Порядок (идемпотентно, заказ не теряется): запись архива (подтверждаем) -> удаление ВСЕХ drv-копий -> удаление master.
# При сбое любого шага master остаётся и переносится на следующий цикл; лимит Q_RETENTION_MAX=20 за цикл.
def _order_close_ts(o, st=None):
    """Момент закрытия заказа: doneT (done) / onCloseT (dec) / statusT / fallback created. -> int ms | None."""
    if not isinstance(o, dict):
        return None
    st = str(st if st is not None else (o.get("status") or ""))
    for f in (("doneT" if st == "done" else "onCloseT"), "statusT", "created"):
        v = _int_or_none(o.get(f))
        if v is not None and v > 0:
            return int(v)
    return None

def archive_path_for(order_key):
    """Путь архива заказа: taxi_users/<BOT_UID>/archive/<orderKey> (v156-fix14/B1, правила v9; '' если BOT_UID неизвестен).
    Ключ заказа экранируется percent-encoding (обычные числовые/буквенные ключи не меняются): в ключах RTDB
    запрещены . $ # [ ] / — иначе PUT архива падал бы и заказ вечно оставался в очереди ретенции."""
    bu = ""
    try:
        bu = safe_id_key(bot_uid(), "BOT_UID")   # C3: BOT_UID — только безопасный
    except Exception:
        bu = ""
    if not bu or order_key in (None, ""):
        return ""
    kk = safe_id_key(order_key, "ключ заказа", 512)   # C3: ключ архива — только безопасный
    if not kk or kk in (".", ".."):
        return ""
    return f"taxi_users/{bu}/{ARCHIVE_SUBDIR}/{urllib.parse.quote(kk, safe='')}"

def _retention_sweep(orders, keys, cycle_now, drv_raw, seen=None, asg=None):
    """v156-fix11 (AUD-34): перенос done/dec старше Q_RETENTION_DAYS дней в архив (bot-узел) и удаление из
    taxi_rozh/orders + ВСЕХ drv-копий (по снимку drv + известные цели/назначения) + чистка seen/asg/state.
    Вызывается ПОСЛЕ wait-sweep в конце цикла раздачи (в all и queue). -> список удалённых ключей.
    Не трогает open/свежие; при ошибке архива/копий/master заказ остаётся (повтор на след. цикле)."""
    if not (Q_RETENTION_DAYS and Q_RETENTION_DAYS > 0):
        return []
    now = int(cycle_now)
    cut = now - int(Q_RETENTION_DAYS * 86400000)
    cands = []
    for k in sorted((orders or {}).keys()):
        kk = str(k)
        if kk.startswith("_"):
            continue
        o = orders.get(k)
        if not isinstance(o, dict):
            continue
        st = str(o.get("status") or "")
        if st not in ("done", "dec"):
            continue
        closed = _order_close_ts(o, st)
        if closed is None or closed <= 0:
            continue
        if closed >= cut:
            continue                       # свежий/не старше N дней — не трогаем
        if closed > now + Q_COPY_MAX_FUTURE_MS:
            continue                       # «закрыт в будущем» — подозрительно, не архивируем
        cands.append((closed, kk))
    if not cands:
        return []
    cands.sort(key=lambda x: (x[0], x[1]))   # сначала самые старые
    bu = ""
    try:
        bu = safe_id_key(bot_uid(), "BOT_UID")   # C3: BOT_UID — только безопасный
    except Exception:
        bu = ""
    if not bu:
        _lease_log_throttled("ret:no-uid", "ретенция: BOT_UID неизвестен — архив невозможен, заказы не удаляю (fail-closed)")
        return []
    removed = []
    qst_changed = False
    for closed, kk in cands[:Q_RETENTION_MAX]:
        o = orders.get(kk)
        if not isinstance(o, dict):
            continue
        apath = archive_path_for(kk)
        if not apath:
            log(f"ретенция: заказ {safe_id(kk, 64) or '?'} — небезопасный ключ заказа, архив невозможен; "
                f"заказ и копии оставлены, повтор на следующем цикле")
            continue
        # 1) архив: полная копия master; без подтверждённой записи НЕ удаляем ничего
        if not _put_retry(apath, _copy.deepcopy(o)):
            log(f"ретенция: заказ {kk} — архив не записан ({apath}); заказ и копии оставлены, повтор на следующем цикле")
            continue
        # 2) все drv-копии заказа: по снимку drv + известные назначения/цели (включая не-назначенных)
        offer = o.get("offer") if isinstance(o.get("offer"), dict) else {}
        extra = []
        for x in (o.get("drvId"), offer.get("uid"), (asg or {}).get(kk) if isinstance(asg, dict) else None):
            if x not in (None, ""):
                extra.append(str(x))
        if isinstance(offer.get("targets"), list):
            extra.extend(str(x) for x in offer["targets"] if x not in (None, ""))
        try:
            _pr = (ST.get("qst") or {}).get("proposals") or {}
            if isinstance(_pr.get(kk), dict) and _pr[kk].get("uid"):
                extra.append(str(_pr[kk]["uid"]))
        except Exception:
            pass
        uids = set()
        if isinstance(drv_raw, dict):
            for uid_, ent in drv_raw.items():
                if str(uid_).startswith("_") or not isinstance(ent, dict):
                    continue
                oo = ent.get("orders")
                if isinstance(oo, dict) and kk in oo:
                    uids.add(str(uid_))
        uids.update(x for x in extra if x)
        failed = []
        n_copies = 0
        for u in sorted(uids):
            if _put_retry(f"taxi_rozh/drv/{u}/orders/{kk}", None):
                n_copies += 1
            else:
                failed.append(u)
        if failed:
            log(f"ретенция: заказ {kk} — архив записан, но drv-копии не удалены ({','.join(failed[:10])}); "
                f"master оставлен, повтор на следующем цикле")
            continue
        # 3) master: только после архива и чистки копий
        if not _put_retry(f"taxi_rozh/orders/{kk}", None):
            log(f"ретенция: заказ {kk} — архив и копии удалены, но master не удалён; повтор на следующем цикле")
            continue
        orders.pop(kk, None)
        try:
            keys.discard(kk)
        except Exception:
            pass
        if seen is not None:
            try:
                seen.discard(kk)
            except Exception:
                pass
        if isinstance(asg, dict):
            asg.pop(kk, None)
        try:
            _q = ST.get("qst")
            if isinstance(_q, dict) and isinstance(_q.get("proposals"), dict) and kk in _q["proposals"]:
                _q["proposals"].pop(kk, None)
                qst_changed = True
        except Exception:
            pass
        removed.append(kk)
        log(f"ретенция: заказ {kk} ({o.get('status')}, закрыт {closed}) — архив {apath}; удалены master и копий {n_copies}"
            + (f" (водители: {','.join(sorted(uids))})" if uids else " (копий не было)"))
    if qst_changed:
        try:
            save_qstate(now)
        except Exception:
            pass
    if removed:
        log(f"ретенция: перенесено в архив {len(removed)} заказ(ов) за цикл (лимит {Q_RETENTION_MAX}): {', '.join(removed[:20])}"
            + (f"; ещё осталось {max(0, len(cands) - len(removed))} — в следующих циклах" if len(cands) > len(removed) else ""))
    else:
        log(f"ретенция: кандидатов {len(cands)}, но переносов нет (ошибки записи) — повтор на следующем цикле")
    return removed


def _q_driver_load(drv_id, orders, props=None, exclude_order=None):
    """v156-fix14 (A2): загрузка водителя = открытые заказы с drvId==drv_id (статусы new/acc/way) + АКТИВНЫЕ
    ПРЕДЛОЖЕНИЯ ему (props[order].uid == drv_id), не отражённые в drvId; один заказ считается максимум один раз.
    exclude_order — сам предлагаемый заказ не считается (проверяем, есть ли МЕСТО под него). -> int."""
    did = str(drv_id)
    ex = None if exclude_order is None else str(exclude_order)
    counted = set()
    n = 0
    if isinstance(orders, dict):
        for k, o in orders.items():
            ks = str(k)
            if ks.startswith("_") or ks == ex or not isinstance(o, dict):
                continue
            if str(o.get("status") or "") not in ("new", "acc", "way"):
                continue
            if str(o.get("drvId") or "") == did:
                counted.add(ks)
                n += 1
    if isinstance(props, dict):
        for k, p in props.items():
            ks = str(k)
            if ks.startswith("_") or ks == ex or ks in counted or not isinstance(p, dict):
                continue
            if str(p.get("uid") or "") != str(drv_id):
                continue
            o = orders.get(ks) if isinstance(orders, dict) else None
            if isinstance(o, dict) and str(o.get("status") or "") not in ("new", "acc", "way"):
                continue
            n += 1
    return n


def _q_load_map(orders, props=None, exclude_order=None, members=None):
    """v156-fix14 (A2): {driver_id: загрузка} по снимку orders/props (exclude_order не считается)."""
    out = {}
    for m in (members or []):
        out[str(m)] = _q_driver_load(m, orders, props, exclude_order)
    return out


def _q_next_by_circle(q, members, rejected=None, loads=None, max_load=None):
    """Следующий по кругу после указателя очереди (lastDriver/lastIdx), кроме rejected. -> (driver|None, idx|None)
    v156-fix14 (A2): если задан max_load — водители без свободных мест (loads[u] >= max_load) пропускаются и НЕ
    считаются отказавшимися (в rejected не добавляются). Среди оставшихся выбирается водитель с МИНИМАЛЬНОЙ
    загрузкой (loads.get(u, 0)); при равенстве — по кругу (первый по порядку обхода от указателя).
    Без loads/max_load — прежнее поведение (все загрузки 0, tie -> по кругу)."""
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
    best = None
    for step in range(n):
        i = (first_i + step) % n
        m = members[i]
        if m in rej:
            continue
        try:
            load = int((loads or {}).get(m, 0) or 0)
        except Exception:
            load = 0
        if max_load is not None and load >= int(max_load):
            continue
        key_ = (load, step)
        if best is None or key_ < best[0]:
            best = (key_, m, i)
    if best is None:
        return None, None
    return best[1], best[2]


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
    if kept and sent == 0:
        _delivery_fail_alert(k, "order_all", "MAX", f"чатов {len(kept)}, попыток на чат {SEND_RETRY}")
    if toks and push_sent == 0:
        _delivery_fail_alert(k, "order_all", "push", f"токенов {len(toks)}")
    if sent + push_sent == 0 and _q_drv_has_me(drv_all) and _q_onshift_ok_count(tu, drv_all) == 0:
        log(f"Раздача: на линии никого — заказ {k} ждёт (всего ok: {_q_ok_user_count(tu)})")
        return 0
    log(f"Заказ {k}: после отказа {exclude_uid} разослан заново: MAX {sent}/{len(kept)}, push {push_sent}")
    return sent + push_sent


def _delete_copies_for_order(order_key, drv_raw, keep_uid=None, extra_uids=None):
    """Удалить driver-копии заказа (по снимку drv + известным targets), кроме keep_uid. -> число удалённых."""
    k = str(order_key)
    keep = str(keep_uid or "")
    uids = set()
    if isinstance(drv_raw, dict):
        for uid, ent in list(drv_raw.items()):
            u = str(uid)
            if u.startswith("_") or not isinstance(ent, dict):
                continue
            oo = ent.get("orders")
            if isinstance(oo, dict) and k in oo:
                uids.add(u)
    for x in (extra_uids or []):
        if x not in (None, ""):
            uids.add(str(x))
    uids.discard(keep)
    n = 0
    for u in sorted(uids):
        if _put_retry(f"taxi_rozh/drv/{u}/orders/{k}", None):
            n += 1
    return n


def _infer_prev_mode(orders, keys, qst=None):
    """Режим предыдущего цикла (если ST['lastMode'] отсутствует — по наличию all-offer/props). -> 'all'|'queue'|None"""
    q = qst if isinstance(qst, dict) else (ST.get("qst") if isinstance(ST.get("qst"), dict) else {})
    has_q = bool((q.get("proposals") or {}))
    has_all = False
    for k in (keys or ()):
        o = orders.get(k) if isinstance(orders, dict) else None
        if not isinstance(o, dict):
            continue
        off = o.get("offer")
        if isinstance(off, dict):
            if str(off.get("kind") or "") == Q_ALL_KIND:
                has_all = True
            elif off.get("uid"):
                has_q = True
    if has_all and not has_q:
        return "all"
    if has_q and not has_all:
        return "queue"
    if has_all and has_q:
        return "queue" if has_q else "all"
    return None


def _cleanup_mode_offers(orders, keys, new_mode, cycle_now, drv_raw=None):
    """v156-fix10 (AUD-32): снять предложения предыдущего режима при смене all<->queue (и зачистить остатки).
    queue->all: queue-offer снимается; принятые копии промоутируются (drvId сохраняется), неотвеченные —
    drvId=null (назначение было только от offer), копии удаляются; ручные назначения без offer не трогаем.
    all->queue: broadcast-offer снимается; при drvId (ручное/принятое) назначение сохраняется, копия цели без offer;
    иначе заказ свободен, копии удаляются. -> (снято_предложений, changed)"""
    qst = qstate()
    props = qst.get("proposals") or {}
    changed = False
    removed = 0
    handled = set()

    def _drv_(o_):
        d_ = o_.get("drvId") if isinstance(o_, dict) else None
        return "" if d_ in (None, "") else str(d_)

    for k in sorted(keys):
        kk = str(k)
        o = orders.get(k)
        if not isinstance(o, dict):
            if k in props:
                props.pop(k, None)
                changed = True
            continue
        off = o.get("offer")
        if not isinstance(off, dict):
            if k in props:
                props.pop(k, None)
                changed = True
            continue
        kind = str(off.get("kind") or "")
        incoming_all = (kind == Q_ALL_KIND)
        if new_mode == "all":
            if incoming_all:
                continue
        else:
            if not incoming_all and k not in props:
                continue
        if kk in handled:
            continue
        handled.add(kk)
        fresh = _read_order_fresh(k)
        if fresh is _UNSET:
            continue
        if fresh is None:
            if k in props:
                props.pop(k, None)
                changed = True
            continue
        if not isinstance(fresh, dict):
            continue
        o = fresh
        orders[k] = o
        off = o.get("offer") if isinstance(o.get("offer"), dict) else off
        kind = str(off.get("kind") or "")
        if not _is_open_order(o):
            if isinstance(o.get("offer"), dict):
                if not _order_write(f"taxi_rozh/orders/{k}", {"offer": None}):
                    continue
                o.pop("offer", None)
            props.pop(k, None)
            removed += 1
            changed = True
            continue
        if new_mode == "all":
            uid_ = str(off.get("uid") or _drv_(o) or "")
            cp = _copy_from_drv_raw(drv_raw, uid_, k) if uid_ else None
            cst = str(cp.get("status") or "") if isinstance(cp, dict) else ""
            if uid_ and cst in ("acc", "way", "done", "dec"):
                patch = {"offer": None}
                pp, _warn, _cst = _progress_patch_from_copy(o, cp, uid_, cycle_now, include_drv=True)
                patch.update(pp)
                if not _order_write(f"taxi_rozh/orders/{k}", patch):
                    continue
                o.update(patch)
                o.pop("offer", None)
                props.pop(k, None)
                changed = True
                removed += 1
                _asg = ST.get("asg")
                if isinstance(_asg, dict):
                    _asg[kk] = uid_
                if cst in ("done", "dec"):
                    _wait_apply_terminal(k, o, cycle_now, uid_)
                _delete_copies_for_order(k, drv_raw, keep_uid=uid_)
                log(f"Заказ {k}: queue->all — водитель {uid_} уже принял ({cst}); назначение сохранено, offer снят")
                continue
            if not _order_write(f"taxi_rozh/orders/{k}", {"drvId": None, "offer": None}):
                continue
            o["drvId"] = None
            o.pop("offer", None)
            props.pop(k, None)
            changed = True
            removed += 1
            _delete_copies_for_order(k, drv_raw, keep_uid=None, extra_uids=[uid_] if uid_ else None)
            _asg = ST.get("asg")
            if isinstance(_asg, dict):
                _asg[kk] = ""
            log(f"Заказ {k}: queue->all — предложение очереди снято, заказ свободен")
        else:
            targets = off.get("targets") if isinstance(off.get("targets"), list) else []
            d_ = _drv_(o)
            if d_:
                if not _order_write(f"taxi_rozh/orders/{k}", {"offer": None}):
                    continue
                o.pop("offer", None)
                # B-10 очистку старого отказа делает queue-шаг 2 при событии назначения (asg сменился);
                # здесь не чистим, чтобы не потерять СВЕЖИЙ отказ водителя от ручного назначения
                _ensure_manual_copy(k, o, d_, drv_raw, cycle_now, offer_none=True, clear_rej=False)
                _delete_copies_for_order(k, drv_raw, keep_uid=d_, extra_uids=targets)
                removed += 1
                changed = True
                log(f"Заказ {k}: all->queue — broadcast снят; назначение {d_} сохранено, копия без offer")
            else:
                if not _order_write(f"taxi_rozh/orders/{k}", {"offer": None}):
                    continue
                o.pop("offer", None)
                _delete_copies_for_order(k, drv_raw, keep_uid=None, extra_uids=targets)
                removed += 1
                changed = True
                log(f"Заказ {k}: all->queue — broadcast снят, копии удалены, заказ свободен")
            props.pop(k, None)
    if changed:
        ST["qst"] = qst
        save_qstate(cycle_now)
    return removed, changed


def _queue_reset_on_all(orders):
    """Совместимость (v156-fix10): снять queue-предложения при переходе в all. Полная логика — _cleanup_mode_offers."""
    props = (qstate().get("proposals") or {})
    has_any = bool(props) or any(isinstance(o, dict) and isinstance(o.get("offer"), dict)
                                 and str(o["offer"].get("kind") or "") != Q_ALL_KIND for o in (orders or {}).values())
    if not has_any:
        return
    keys = [str(k) for k in (orders or {}).keys() if not str(k).startswith("_")]
    _cleanup_mode_offers(orders, keys, "all", _q_now_ms())


def _track_qstat(orders, keys):
    """v156: снимок статусов прошлого цикла для событий done (гео-приоритет) и переходов open->done/dec (wait-clamp).
    -> (done_events [(k, drv)], closed_keys set)"""
    qstat = ST.get("qstat")
    if not isinstance(qstat, dict):
        qstat = {}
    done_events = []
    closed_keys = set()
    new_stat = {}
    for k in sorted(keys or ()):
        o = orders.get(k) if isinstance(orders, dict) else None
        if not isinstance(o, dict):
            continue
        st = str(o.get("status") or "")
        d_ = o.get("drvId")
        d_ = "" if d_ in (None, "") else str(d_)
        prev = qstat.get(k) if isinstance(qstat.get(k), dict) else None
        if prev and prev.get("s") in ("new", "acc", "way"):
            if st == "done" and d_ and str(prev.get("d") or "") == d_:
                done_events.append((k, d_))
            if st in ("done", "dec"):
                closed_keys.add(str(k))
        if st not in ("done", "dec"):
            new_stat[k] = {"s": st, "d": d_}
    ST["qstat"] = new_stat
    return done_events, closed_keys


def _queue_poll_locked(orders, keys, seen, wm, new_keys, qcfg, cycle_now=None, done_events=None, closed_keys=None):
    """v156 + fix10 (AUD-10/23/24/25/26/31/32): цикл раздачи в режиме «По очереди» (под STATE_LOCK).
    fix10: одна точка now (cycle_now); props восстанавливаются из master order.offer (single source of truth);
    отсутствующая копия восстанавливается; перед новым offer — свежее чтение master, проверка записей/ретраи;
    выбывшие (offShift/paused/fired) снимаются ДО accept/reject/timeout; отказ — по маркеру/копии без часов;
    новый offer очищает rejectedBy[target]/rej в копии/маркере; лимит Q_ACTIVE_OFFERS_MAX активных предложений."""
    now_ms = int(cycle_now if cycle_now is not None else _q_now_ms())
    timeout = int(qcfg.get("timeout") or Q_TIMEOUT_DEFAULT)
    to_ms = timeout * 1000
    try:
        max_orders = int(qcfg.get("maxActiveOrdersPerDriver") or Q_MAX_ACTIVE_DEFAULT)
    except Exception:
        max_orders = Q_MAX_ACTIVE_DEFAULT
    if max_orders < Q_MAX_ACTIVE_MIN or max_orders > Q_MAX_ACTIVE_MAX:
        max_orders = Q_MAX_ACTIVE_DEFAULT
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

    # --- 1) taxi_users + drivers + drv: состав очереди, фильтры paused/fired, push-токены ---
    # v156-fix11 (AUD-34): читаем через TTL-кэш (внутри цикла — единый снимок; TTL 7 с между циклами)
    try:
        tu = read_cache_get("taxi_users")
    except FbError as e:
        log(f"очередь: taxi_users не прочитан — цикл пропущен: {e}")
        return
    if not isinstance(tu, dict):
        tu = {}
    try:
        drivers_raw = read_cache_get("taxi_rozh/drivers")
    except FbError as e:
        log(f"очередь: drivers не прочитан — цикл пропущен: {e}")
        return
    if drivers_raw is None:
        drivers_raw = {}
    try:
        drv_raw = read_cache_get("taxi_rozh/drv")
    except FbError as e:
        log(f"очередь: drv не прочитан — цикл пропущен: {e}")
        return
    _drv_src = drv_raw if _q_drv_has_me(drv_raw) else None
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

    # --- 1b) чистка фантомных копий + промоушен terminal-копий назначенного водителя (AUD-04/24/25) ---
    _cleanup_stale_copies(orders, drv_raw)
    _promote_assigned_terminal_copies(orders, keys, drv_raw, now_ms)

    # --- 1c) восстановление props из master order.offer (AUD-24: single source of truth — RTDB) ---
    def _offer_from_copy_ok(cp_, uid_, off_):
        if not isinstance(cp_, dict):
            return False
        if str(cp_.get("drvId") or "") != str(uid_):
            return False
        co = cp_.get("offer")
        if not isinstance(co, dict):
            return False
        return (str(co.get("uid") or "") == str(uid_) and str(co.get("kind") or "") == str(off_.get("kind") or "")
                and str(co.get("at")) == str(off_.get("at")) and str(co.get("until")) == str(off_.get("until")))

    for k in sorted(props.keys()):
        if k not in keys:
            props.pop(k, None)
            q_changed = True

    for k in sorted(keys):
        o = orders.get(k)
        off = o.get("offer") if isinstance(o, dict) else None
        if not _open(o):
            if k in props:
                props.pop(k, None)
                q_changed = True
            continue
        d_ = _drv(o)
        active_q = (isinstance(off, dict) and str(off.get("kind") or "") != Q_ALL_KIND
                    and off.get("uid") not in (None, "") and d_ and str(off.get("uid")) == d_)
        if not active_q:
            if isinstance(off, dict):
                # offer без валидного drvId/uid (ручное переназначение/сбой/чужой kind) — неактивен:
                # снимаем (AUD-24 «offer=null у неактивных»), лишние копии удаляем, копию текущего назначения не трогаем
                if _order_write(f"taxi_rozh/orders/{k}", {"offer": None}):
                    o2 = dict(o)
                    o2.pop("offer", None)
                    orders[k] = o2
                    _delete_copies_for_order(k, drv_raw, keep_uid=d_ or None,
                                             extra_uids=[off.get("uid")] if off.get("uid") not in (None, "") else None)
                    log(f"Заказ {k}: неактивный offer (kind={off.get('kind')!r}, uid={off.get('uid')!r}, drvId={d_ or '—'}) снят; копии-фантомы удалены")
                else:
                    log(f"Заказ {k}: не удалось снять неактивный offer — повтор на следующем цикле")
            if k in props:
                props.pop(k, None)
                q_changed = True
            continue
        uid_ = str(off.get("uid"))
        kind = str(off.get("kind") or "queue")
        forced = bool(off.get("forced")) or kind == "forced"
        if forced:
            kind = "forced"
        at = _sane_client_ts(off.get("at"), now_ms, max_age_ms=None) or now_ms
        until = _int_or_none(off.get("until"))
        exp = until if (until is not None and until > 0) else (at + to_ms)
        if exp <= at:
            exp = at + to_ms
        toff = _int_or_none(off.get("timeout"))
        if toff is None or toff <= 0:
            toff = timeout
        existing = props.get(k) if isinstance(props.get(k), dict) else None
        # v156-fix10 (уточнение lead): rejected/rejectedAt восстанавливаем не только из props, но и из
        # master.rejectedBy — иначе после рестарта без queueState очередь снова предложит уже отказавшимся
        # и не дойдёт до forced. Порядок: сначала rejected из props (текущий круг), затем недостающие из
        # rejectedBy по возрастанию timestamp (порядок отказов).
        rej_existing = list((existing or {}).get("rejected") or [])
        rej_at = dict((existing or {}).get("rejectedAt") or {})
        rej_master = []
        _rb = o.get("rejectedBy") if isinstance(o.get("rejectedBy"), dict) else {}
        for _rk, _rv in _rb.items():
            _rks = str(_rk)
            if not _rks or _rks.startswith("_"):
                continue
            _rts = _int_or_none(_rv)
            rej_master.append((_rts if _rts is not None else 0, _rks))
            if _rts is not None and _rks not in rej_at:
                rej_at[_rks] = _rts
        rej_master.sort(key=lambda x: (x[0], x[1]))
        rej_merged = rej_existing + [u for _ts, u in rej_master if u not in rej_existing]
        new_prop = {"uid": uid_, "assignedAt": at, "expireAt": exp, "forced": bool(forced), "kind": kind,
                    "rejected": rej_merged, "rejectedAt": rej_at, "round": 1, "timeout": int(toff)}
        if (not existing
                or any(str(existing.get(f)) != str(new_prop.get(f)) for f in ("uid", "assignedAt", "expireAt", "forced", "kind", "timeout"))
                or list(existing.get("rejected") or []) != rej_merged
                or dict(existing.get("rejectedAt") or {}) != rej_at):
            props[k] = new_prop
            q_changed = True
        if k not in asg:
            asg[k] = uid_
            state_changed = True
        cp = _copy_from_drv_raw(drv_raw, uid_, k)
        if not _offer_from_copy_ok(cp, uid_, off):
            fresh = _read_order_fresh(k)
            if fresh is _UNSET:
                continue
            if not isinstance(fresh, dict) or not _is_open_order(fresh):
                if isinstance(fresh, dict):
                    orders[k] = fresh
                continue
            if _drv(fresh) != uid_ or not isinstance(fresh.get("offer"), dict) or str(fresh["offer"].get("uid") or "") != uid_:
                log(f"очередь: заказ {k} изменился при восстановлении копии ({uid_}) — пропускаю")
                continue
            off6 = _offer_copy_6(uid_, at, exp, forced, kind, toff)
            if isinstance(cp, dict) and str(cp.get("drvId") or "") == uid_:
                if not _patch_retry(f"taxi_rozh/drv/{uid_}/orders/{k}", {"offer": off6}):
                    log(f"очередь: заказ {k} — не удалось восстановить offer в копии {uid_}")
            else:
                cp_new = _order_copy_from_master(fresh, uid_, off6, status_override=str(fresh.get("status") or "new"),
                                                 fresh_new=(str(fresh.get("status") or "") == "new"))
                if not _put_retry(f"taxi_rozh/drv/{uid_}/orders/{k}", cp_new):
                    log(f"очередь: заказ {k} — не удалось восстановить копию {uid_} по master.offer")
        # предложение просрочено — обработается в шаге 5 (timeout) в этом же цикле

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
        had_offer = False
        if k in props:
            props.pop(k, None)
            q_changed = True
        if isinstance(o.get("offer"), dict):
            had_offer = True
            if _order_write(f"taxi_rozh/orders/{k}", {"offer": None}):
                o2 = dict(o)
                o2.pop("offer", None)
                orders[k] = o2
                o = o2
            else:
                log(f"Заказ {k}: ручное вмешательство — не удалось снять offer (повтор на следующем цикле)")
        if nd:
            # B-10: новое ручное назначение — чистим старый отказ целевого и обеспечиваем копию без offer
            _clear_target_rejection(k, o, nd, drv_raw, now_ms)
            _ensure_manual_copy(k, o, nd, drv_raw, now_ms, offer_none=True)
        if nd and not _paused(nd):
            send_driver_notice(nd, assign_body_for(o), "order_assigned", k, tokens=push_tokens, taxi_users=tu)
        if od and od != nd and not _paused(od):
            send_driver_notice(od, unassign_body_for(o), "order_unassigned", k, tokens=push_tokens, taxi_users=tu)
        if had_offer:
            _delete_copies_for_order(k, drv_raw, keep_uid=nd or None)
        log(f"Заказ {k}: ручное назначение {od or '—'} -> {nd or '—'} (вне очереди)")

    # --- 3) позиции водителей из live-трека (для гео-приоритета при done); AUD-25/26: t только разумный ---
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
        k_s = safe_id_key(k, "ключ заказа")          # C3: ключ заказа/трека из БД — только безопасный
        tk_s = safe_id_key(tk, "trackKey")
        if not k_s or not tk_s:
            log(f"Заказ {safe_id(k, 64) or '?'}: трек — небезопасный ключ заказа/трека, чтение пропущено")
            continue
        tr = _q_get(f"taxi_rozh/track/{k_s}/{tk_s}")
        if not isinstance(tr, dict) or tr.get("lat") is None or tr.get("lon") is None:
            continue
        try:
            la, lo = float(tr.get("lat")), float(tr.get("lon"))
        except Exception:
            continue
        if not (-90.0 <= la <= 90.0 and -180.0 <= lo <= 180.0):
            continue
        tt = _sane_client_ts(tr.get("t"), now_ms, max_age_ms=Q_POS_MAX_AGE_MS)
        if tt is None:
            log(f"Заказ {k}: трек {tk} — t={tr.get('t')!r} вне разумного окна (15 мин/будущее) — игнорирую")
            continue
        old = qpos.get(d_)
        try:
            old_t = int(float(old[2])) if (isinstance(old, (list, tuple)) and len(old) >= 3) else -1
        except Exception:
            old_t = -1
        if tt >= old_t:
            qpos[d_] = [la, lo, tt]

    # --- 4) снимок статусов: события done (кто завершил заказ) и closed (wait-clamp) ---
    if done_events is None:
        done_events, closed_keys = _track_qstat(orders, keys)
    if closed_keys is None:
        closed_keys = set()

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
        """v156-fix10: создать/заменить предложение заказа queue-водителю. Свежее чтение master, копия ДО master patch,
        проверка/ретраи записей, rollback копии при сбое master; отказ при terminal/чужом drvId; очистка
        rejectedBy[target] в копии и rej-маркера. -> (sent, failed) | None (отменено/ошибка; состояние не двигаем)."""
        nonlocal q_changed, state_changed
        uid_ = str(drv_id)
        at = now_ms
        until = at + to_ms
        offer = _offer_copy_6(uid_, at, until, bool(forced), kind, timeout)
        prop = {"uid": uid_, "assignedAt": at, "expireAt": until, "forced": bool(forced), "kind": kind,
                "rejected": list(rejected or []), "rejectedAt": dict(rejected_at or {}), "round": 1,
                "timeout": timeout}
        snap_drv = _drv(orders.get(order_key))
        fresh = _read_order_fresh(order_key)
        if fresh is _UNSET:
            return None
        if not isinstance(fresh, dict):
            log(f"Заказ {order_key}: исчез перед предложением {uid_} — отменено")
            return None
        if not _open(fresh):
            log(f"Заказ {order_key}: уже закрыт ({_status(fresh)}) перед предложением {uid_} — отменено")
            orders[order_key] = fresh
            return None
        fdrv = _drv(fresh)
        if fdrv == uid_ and snap_drv != uid_:
            log(f"Заказ {order_key}: drvId уже назначен водителю {uid_} (ручное назначение) — offer не создаю")
            orders[order_key] = fresh
            return None
        if fdrv not in ("", snap_drv):
            log(f"Заказ {order_key}: drvId изменился ({snap_drv or '—'} -> {fdrv or '—'}) — предложение {uid_} отменено")
            orders[order_key] = fresh
            return None
        if _status(fresh) != "new":
            log(f"Заказ {order_key}: статус {_status(fresh)} не new — предложение {uid_} отменено")
            orders[order_key] = fresh
            return None
        # v156-fix14 (A2): повторная проверка ёмкости водителя перед созданием предложения (защита от гонок)
        if _q_driver_load(uid_, orders, props, exclude_order=order_key) >= max_orders:
            log(f"Заказ {order_key}: у водителя {uid_} нет свободных мест (лимит {max_orders} активных заказов) — предложение отменено")
            orders[order_key] = fresh
            return None
        # очистка старого отказа целевого водителя (маркер + rejectedBy в новой копии)
        if not _put_retry(f"taxi_rozh/drv/{uid_}/rej/{order_key}", None):
            log(f"Заказ {order_key}: не удалось очистить старый rej-маркер {uid_} — offer отложен")
            return None
        cp_new = _order_copy_from_master(fresh, uid_, offer, status_override="new", fresh_new=True)
        cpath = f"taxi_rozh/drv/{uid_}/orders/{order_key}"
        if not _put_retry(cpath, cp_new):
            log(f"Заказ {order_key}: копия {uid_} не записана — предложение отменено (состояние не двигаем)")
            return None
        if not _order_write(f"taxi_rozh/orders/{order_key}", {"drvId": uid_, "offer": dict(offer)}):
            if not _put_retry(cpath, None):
                log(f"Заказ {order_key}: master.offer не записан и копия {uid_} не откатана (почистит cleanup)")
            log(f"Заказ {order_key}: master.offer не записан — предложение {uid_} отменено (копия откатана)")
            return None
        if snap_drv and snap_drv != uid_:
            if not _put_retry(f"taxi_rozh/drv/{snap_drv}/orders/{order_key}", None):
                log(f"Заказ {order_key}: старая копия {snap_drv} не удалена (почистит cleanup)")
        new_o = dict(fresh)
        new_o["drvId"] = uid_
        new_o["offer"] = dict(offer)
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
        text = forced_body_for(fresh) if forced else offer_body_for(fresh, timeout, kind)
        typ = "order_forced" if forced else "order_offered"
        sent, failed = send_driver_notice(uid_, text, typ, order_key, tokens=push_tokens, taxi_users=tu)
        log(f"Заказ {order_key}: предложен водителю {uid_} ({kind}{', принудительно' if forced else ''}); уведомлено каналов: {sent}"
            + (f", ошибок {failed}" if failed else ""))
        return sent, failed

    def _next_offer_or_force(order_key, o, rejected, rejected_at):
        """Передать заказ следующему (кроме rejected); все отказались -> принудительно первому отказавшемуся.
        v156-fix14 (A2): учитывается загрузка водителя (открытые заказы new/acc/way + активные предложения;
        сам заказ не считается). Следующий — только среди водителей со свободной ёмкостью (< max_orders):
        минимальная загрузка, при равенстве — по кругу. Водители без свободных мест пропускаются и НЕ считаются
        отказавшимися (в rejected не попадают). Полный круг -> принудительно ПЕРВОМУ отказавшемуся, У КОТОРОГО
        ЕСТЬ ЁМКОСТЬ. Если свободных мест нет ни у кого (или назначить некого) — предложение снимается
        (drvId/offer=null), копии удаляются, заказ ОСТАЁТСЯ В ОЧЕРЕДИ (свободен, ждёт места; не отказ водителя).
        -> True (создано предложение) | False (заказ освобождён/ждёт в очереди) | None (ошибка записи)."""
        nonlocal state_changed, q_changed
        loads = _q_load_map(orders, props, exclude_order=order_key, members=members)
        nd, _idx = _q_next_by_circle(qst, members, rejected, loads=loads, max_load=max_orders)
        if nd:
            r = _new_offer(order_key, o, nd, "queue", rejected, rejected_at, False, True)
            return True if r is not None else None
        forced_drv = None
        for r_ in rejected:
            if r_ in members and int(loads.get(r_, 0) or 0) < max_orders:
                forced_drv = r_
                break
        if forced_drv:
            r = _new_offer(order_key, o, forced_drv, "forced", rejected, rejected_at, True, False)
            if r is not None:
                log(f"Заказ {order_key}: полный круг — назначен принудительно водителю {forced_drv}")
                return True
            return None
        prev_uid = _drv(orders.get(order_key))
        fresh = _read_order_fresh(order_key)
        if fresh is _UNSET:
            return None
        if isinstance(fresh, dict) and not _is_open_order(fresh):
            orders[order_key] = fresh
            props.pop(order_key, None)
            q_changed = True
            return False
        if isinstance(fresh, dict) and _drv(fresh) and _drv(fresh) != prev_uid and str(asg.get(str(order_key)) or "") != _drv(fresh):
            # ручное назначение во время передачи — не снимаем
            orders[order_key] = fresh
            props.pop(order_key, None)
            q_changed = True
            return False
        if not _order_write(f"taxi_rozh/orders/{order_key}", {"drvId": None, "offer": None}):
            log(f"Заказ {order_key}: не удалось освободить заказ (drvId/offer) — повтор на следующем цикле")
            return None
        if prev_uid:
            if not _put_retry(f"taxi_rozh/drv/{prev_uid}/orders/{order_key}", None):
                log(f"Заказ {order_key}: копия {prev_uid} не удалена при освобождении (почистит cleanup)")
        _delete_copies_for_order(order_key, drv_raw, keep_uid=None)
        o3 = dict(fresh) if isinstance(fresh, dict) else (dict(o) if isinstance(o, dict) else {})
        o3["drvId"] = None
        o3.pop("offer", None)
        orders[order_key] = o3
        props.pop(order_key, None)
        asg[str(order_key)] = ""
        q_changed = True
        state_changed = True
        if not members:
            log(f"Раздача: на линии никого — заказ {order_key} ждёт (всего ok: {n_ok})")
        elif any(int(loads.get(m, 0) or 0) < max_orders for m in members):
            log(f"Заказ {order_key}: назначить некого (очередь пуста/все отказавшиеся не на линии) — предложение снято, заказ снова свободен")
        else:
            log(f"Заказ {order_key}: свободных мест у водителей нет (лимит {max_orders} активных заказов на водителя) — "
                f"предложение снято, заказ остаётся в очереди (не отказ водителя)")
        return False

    def _transfer_cleanup(order_key, old_uid, res):
        """После успешной передачи/освобождения — удалить маркер и копию прежнего водителя."""
        if res is None or old_uid in (None, ""):
            return
        _put_retry(f"taxi_rozh/drv/{old_uid}/rej/{order_key}", None)
        _put_retry(f"taxi_rozh/drv/{old_uid}/orders/{order_key}", None)

    # --- 5) активные предложения: доступность водителя -> принятие -> ручное вмешательство -> отказ -> таймаут ---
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
        # 5a) AUD-23: водитель выбыл (offShift/paused/fired/удалён) — снять ДО accept/reject/timeout
        if uid_ not in members or _paused(uid_):
            rejected = list(prop.get("rejected") or [])
            rejected_at = dict(prop.get("rejectedAt") or {})
            log(f"Заказ {order_key}: водитель {uid_} выбыл (offShift/paused/fired/удалён) — предложение снято, передаю дальше")
            res = _next_offer_or_force(order_key, o, rejected, rejected_at)
            _transfer_cleanup(order_key, uid_, res)
            continue
        st = _status(o)
        # 5b) принятие: master acc/way ИЛИ копия водителя acc/way/done/dec (БЕЗ сравнения statusT с assignedAt)
        accepted = st in ("acc", "way")
        _cp = _copy_of(order_key, uid_) if st in ("new", "acc", "way") else None
        cst = str(_cp.get("status") or "") if isinstance(_cp, dict) else ""
        if not accepted and cst in ("acc", "way", "done", "dec"):
            accepted = True
        if accepted:
            fresh = _read_order_fresh(order_key)
            if fresh is _UNSET:
                continue
            if not isinstance(fresh, dict):
                props.pop(order_key, None)
                q_changed = True
                continue
            if not _is_open_order(fresh):
                orders[order_key] = fresh
                props.pop(order_key, None)
                q_changed = True
                continue
            if _drv(fresh) != uid_:
                orders[order_key] = fresh
                props.pop(order_key, None)
                q_changed = True
                continue
            # v156-fix14 (A2): повторная проверка лимита в момент ПРИНЯТИЯ (защита от гонок). Пока висело
            # предложение, у водителя могли появиться другие активные заказы/предложения: если загрузка без учёта
            # этого заказа >= лимита — принятие НЕ подтверждаем: предложение снимается (drvId/offer=null), копия
            # удаляется, заказ возвращается в очередь (водитель НЕ считается отказавшимся). Если принятие уже в
            # master (acc/way — ручное/диспетчерское), не воюем с ним: только предупреждение в лог.
            _other_load = _q_driver_load(uid_, orders, props, exclude_order=order_key)
            if _other_load >= max_orders:
                if st in ("acc", "way"):
                    log(f"Заказ {order_key}: принятие {uid_} — лимит {max_orders} активных заказов превышен "
                        f"({_other_load} других), но master уже {st} (вне очереди) — оставляю")
                else:
                    if not _order_write(f"taxi_rozh/orders/{order_key}", {"drvId": None, "offer": None}):
                        log(f"Заказ {order_key}: принятие {uid_} превышает лимит {max_orders} ({_other_load} других), "
                            f"но снять предложение не удалось — повтор на следующем цикле")
                        continue
                    if not _put_retry(f"taxi_rozh/drv/{uid_}/orders/{order_key}", None):
                        log(f"Заказ {order_key}: копия {uid_} не удалена при отмене принятия (почистит cleanup)")
                    _delete_copies_for_order(order_key, drv_raw, keep_uid=None)
                    o3 = dict(fresh)
                    o3["drvId"] = None
                    o3.pop("offer", None)
                    orders[order_key] = o3
                    props.pop(order_key, None)
                    asg[str(order_key)] = ""
                    state_changed = True
                    q_changed = True
                    log(f"Заказ {order_key}: принятие {uid_} отклонено — лимит {max_orders} активных заказов на водителя "
                        f"уже занят ({_other_load} других); предложение снято, заказ возвращён в очередь")
                    rejected = list(prop.get("rejected") or [])
                    rejected_at = dict(prop.get("rejectedAt") or {})
                    res = _next_offer_or_force(order_key, o3, rejected, rejected_at)
                    if res is not None:
                        _transfer_cleanup(order_key, uid_, res)
                    continue
            patch = {"offer": None}
            if isinstance(_cp, dict) and cst in ("acc", "way", "done", "dec"):
                pp, warn, _c2 = _progress_patch_from_copy(fresh, _cp, uid_, now_ms, include_drv=True)
                patch.update(pp)
                if warn:
                    log(f"Заказ {order_key}: принятие {uid_} — проигнорированы неразумные поля копии {sorted(set(warn))}")
            if not _order_write(f"taxi_rozh/orders/{order_key}", patch):
                log(f"Заказ {order_key}: принятие {uid_} не записано в master — повтор на следующем цикле")
                continue
            o2 = dict(fresh)
            o2.update(patch)
            o2.pop("offer", None)
            orders[order_key] = o2
            props.pop(order_key, None)
            q_changed = True
            asg[str(order_key)] = uid_
            state_changed = True
            if cst in ("done", "dec"):
                log(f"Заказ {order_key}: водитель {uid_} принял, копия terminal ({cst}) — закрытие промоутировано, wait-clamp")
                _wait_apply_terminal(order_key, o2, now_ms, uid_)
            else:
                log(f"Заказ {order_key}: водитель {uid_} принял — предложение снято" + (f" (из копии: {cst})" if cst else ""))
            continue
        # 5c) ручное переназначение (drvId изменился не нами) — уже обработано в шаге 2
        if _drv(o) != uid_:
            if isinstance(o.get("offer"), dict):
                if _order_write(f"taxi_rozh/orders/{order_key}", {"offer": None}):
                    o2 = dict(o)
                    o2.pop("offer", None)
                    orders[order_key] = o2
                    _delete_copies_for_order(order_key, drv_raw, keep_uid=_drv(o) or None, extra_uids=[uid_])
                    log(f"Заказ {order_key}: drvId изменён вне очереди ({uid_} -> {_drv(o) or '—'}) — offer снят, лишние копии удалены")
            props.pop(order_key, None)
            q_changed = True
            continue
        # 5d) отказ водителя: маркер drv/<uid>/rej/<k> ИЛИ rejectedBy[uid] в копии — без сравнения с часами
        rej_ts = 0
        marker = _rej_marker(order_key, uid_)
        if marker:
            rej_ts = _rej_ts(marker, now_ms)
        if not rej_ts and isinstance(_cp, dict):
            rbc = _cp.get("rejectedBy")
            if isinstance(rbc, dict) and uid_ in rbc:
                rej_ts = _rej_ts(rbc.get(uid_), now_ms)
        if rej_ts:
            if prop_forced:
                # принудительное назначение отклонить нельзя — маркер/копию игнорируем и чистим
                _put_retry(f"taxi_rozh/drv/{uid_}/rej/{order_key}", None)
                if isinstance(_cp, dict) and isinstance(_cp.get("rejectedBy"), dict) and uid_ in _cp["rejectedBy"]:
                    _put_retry(f"taxi_rozh/drv/{uid_}/orders/{order_key}/rejectedBy/{uid_}", None)
                continue
            rb = dict(o.get("rejectedBy")) if isinstance(o.get("rejectedBy"), dict) else {}
            rb[uid_] = rej_ts
            # rejectedBy только добавляет ключ -> merge_maps=True: один PATCH на действие (fix11 п.8)
            if not _order_write(f"taxi_rozh/orders/{order_key}", {"rejectedBy": rb}, merge_maps=True):
                log(f"Заказ {order_key}: отказ {uid_} не записан в master — повтор на следующем цикле")
                continue
            o2 = dict(o)
            o2["rejectedBy"] = rb
            orders[order_key] = o2
            rejected = list(prop.get("rejected") or [])
            if uid_ not in rejected:
                rejected.append(uid_)
            rejected_at = dict(prop.get("rejectedAt") or {})
            rejected_at[uid_] = rej_ts
            # prop оставляем (обновлённым) до успешной передачи; при сбое — повторим отказ на след. цикле
            props[order_key] = dict(prop)
            props[order_key]["rejected"] = rejected
            props[order_key]["rejectedAt"] = rejected_at
            q_changed = True
            log(f"Заказ {order_key}: водитель {uid_} отклонил — передаю дальше")
            res = _next_offer_or_force(order_key, o2, rejected, rejected_at)
            if res is not None:
                _transfer_cleanup(order_key, uid_, res)
            continue
        # 5e) таймаут (у принудительного предложения таймаута нет)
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
            props[order_key] = dict(prop)
            props[order_key]["rejected"] = rejected
            props[order_key]["rejectedAt"] = rejected_at
            q_changed = True
            log(f"Заказ {order_key}: водитель {uid_} не ответил за {timeout} с — передаю дальше")
            res = _next_offer_or_force(order_key, o, rejected, rejected_at)
            if res is not None:
                _transfer_cleanup(order_key, uid_, res)
            continue

    # 5f) отказ от ручного назначения (заказ с drvId, но без предложения очереди; назначение уже известно в asg)
    for k in sorted(keys):
        if k in props:
            continue
        o = orders.get(k)
        if not _open(o) or _status(o) != "new":
            continue
        d_ = _drv(o)
        if not d_:
            continue
        if k not in asg or str(asg.get(k) or "") != d_:
            continue   # новое/сменившееся назначение обрабатывается после очистки старого отказа
        rej_ts = 0
        marker = _rej_marker(k, d_)
        if marker:
            rej_ts = _rej_ts(marker, now_ms)
        if not rej_ts:
            c5 = _copy_of(k, d_)
            rbc5 = c5.get("rejectedBy") if isinstance(c5, dict) else None
            if isinstance(rbc5, dict) and d_ in rbc5:
                rej_ts = _rej_ts(rbc5.get(d_), now_ms)
        if not rej_ts:
            continue
        rb = dict(o.get("rejectedBy")) if isinstance(o.get("rejectedBy"), dict) else {}
        rb[d_] = rej_ts
        if not _order_write(f"taxi_rozh/orders/{k}", {"rejectedBy": rb}, merge_maps=True):
            continue
        o2 = dict(o)
        o2["rejectedBy"] = rb
        orders[k] = o2
        asg[k] = ""
        state_changed = True
        _put_retry(f"taxi_rozh/drv/{d_}/rej/{k}", None)
        _put_retry(f"taxi_rozh/drv/{d_}/orders/{k}", None)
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
        if _active_offer_count(orders, keys) >= Q_ACTIVE_OFFERS_MAX:
            log(f"Раздача: лимит активных предложений ({Q_ACTIVE_OFFERS_MAX}) — гео-приоритет {done_k} отложен")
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
        _geo_other = _q_driver_load(done_drv, orders, props, exclude_order=k2)
        if _geo_other >= max_orders:
            log(f"Заказ {k2}: гео-приоритет отложен — у водителя {done_drv} нет свободных мест "
                f"(лимит {max_orders} активных заказов, занято {_geo_other})")
            continue
        log(f"Заказ {k2}: гео-приоритет — водитель {done_drv} завершил {done_k}, ближайший неразданный заказ ({int(dist)} м)")
        r = _new_offer(k2, orders.get(k2) or o2, done_drv, "geo", [], {}, False, True)
        if r is not None and k2 not in seen:
            seen.add(k2)
            state_changed = True

    # --- 7) новые заказы (open не отбрасываем по created<=wm; закрытые — по wm; без created — см. _poll_orders_locked) ---
    for k, created in new_keys:
        o = orders.get(k)
        if not _open(o):
            seen.add(k)
            if created is not None:
                wm = max(wm, min(int(created), now_ms))
            state_changed = True
            continue
        if k in props:
            seen.add(k)
            if created is not None:
                wm = max(wm, min(int(created), now_ms))
            state_changed = True
            continue
        d_ = _drv(o)
        if d_:
            # ручное назначение при создании: чистим старый отказ, обеспечиваем копию, уведомляем только назначенного
            _clear_target_rejection(k, o, d_, drv_raw, now_ms)
            _ensure_manual_copy(k, o, d_, drv_raw, now_ms, offer_none=True)
            if _paused(d_):
                log(f"Заказ {k}: назначен водителю {d_}, но он снят с линии/отстранён — уведомление не шлём")
                seen.add(k)
                asg[str(k)] = d_
                if created is not None:
                    wm = max(wm, min(int(created), now_ms))
                state_changed = True
                continue
            sent1, failed1 = send_driver_notice(d_, assign_body_for(o), "order_assigned", k, tokens=push_tokens, taxi_users=tu)
            if sent1 > 0 or failed1 == 0:
                seen.add(k)
                asg[str(k)] = d_
                if created is not None:
                    wm = max(wm, min(int(created), now_ms))
                state_changed = True
            else:
                log(f"Заказ {k}: уведомление о назначении не доставлено (временная ошибка) — повтор на следующем цикле")
            continue
        offered = False
        limit_hit = False
        cap_hit = False
        if members and _active_offer_count(orders, keys) >= Q_ACTIVE_OFFERS_MAX:
            limit_hit = True
        if not limit_hit:
            if bh_on:
                bh_drv = _q_find_backhaul(o, orders, keys, members, bh_pts, _geo(), bh_groups)
                if bh_drv and _q_driver_load(bh_drv, orders, props, exclude_order=k) >= max_orders:
                    log(f"Заказ {k}: обратка отложена — у водителя {bh_drv} нет свободных мест (лимит {max_orders} активных заказов)")
                    bh_drv = ""
                if bh_drv:
                    r = _new_offer(k, o, bh_drv, "backhaul", [], {}, False, False)
                    offered = r is not None
            if not offered and members:
                _loads = _q_load_map(orders, props, exclude_order=k, members=members)
                nd, _ix = _q_next_by_circle(qst, members, [], loads=_loads, max_load=max_orders)
                if nd:
                    r = _new_offer(k, o, nd, "queue", [], {}, False, True)
                    offered = r is not None
                else:
                    cap_hit = True
        if not offered:
            if limit_hit:
                log(f"Раздача: лимит активных предложений ({Q_ACTIVE_OFFERS_MAX}) — заказ {k} ждёт свободного слота")
                continue   # не помечаем seen/wm — не теряем
            if not members:
                log(f"Раздача: на линии никого — заказ {k} ждёт (всего ok: {n_ok})")
            else:
                if cap_hit:
                    log(f"Раздача: у водителей нет свободных мест (лимит {max_orders} активных заказов на водителя) — заказ {k} остаётся в очереди")
                # AUD-24: есть водители, но offer не создан (сбой записи/terminal/чужой drvId/нет ёмкости) — seen/wm не
                # двигаем, повторим на следующем цикле (иначе ручное назначение/свежий заказ потерялись бы); без мест
                # заказ просто ждёт в очереди (не отказ водителя)
                continue
        seen.add(k)
        if created is not None:
            wm = max(wm, min(int(created), now_ms))
        state_changed = True

    # --- 8) неразданные заказы (new, без водителя, без предложения) -> карусель (с лимитом AUD-31) ---
    und = _undistributed()
    if und:
        if members:
            cap_logged = False
            for c2, k2, o2 in und:
                if _active_offer_count(orders, keys) >= Q_ACTIVE_OFFERS_MAX:
                    log(f"Раздача: лимит активных предложений ({Q_ACTIVE_OFFERS_MAX}) — заказ {k2} и следующие ждут свободного слота")
                    break
                _loads = _q_load_map(orders, props, exclude_order=k2, members=members)
                nd, _ix = _q_next_by_circle(qst, members, [], loads=_loads, max_load=max_orders)
                if not nd:
                    if not cap_logged:
                        log(f"Раздача: у водителей нет свободных мест (лимит {max_orders} активных заказов на водителя) — заказ {k2} и следующие остаются в очереди")
                        cap_logged = True
                    break
                r = _new_offer(k2, orders.get(k2) or o2, nd, "queue", [], {}, False, True)
                if r is None:
                    continue
                if k2 not in seen:
                    seen.add(k2)
                    if c2 > wm:
                        wm = min(c2, now_ms)
                    state_changed = True
        else:
            for _c2, _k2, _o2 in und:
                log(f"Раздача: на линии никого — заказ {_k2} ждёт (всего ok: {n_ok})")

    # --- 9) wait-clamp по terminal-master (переход open->done/dec + недавние ≤24ч; идемпотентно waitSrvAt) ---
    _wait_sweep(orders, keys, now_ms, closed_keys)

    # --- 9b) v156-fix11 (AUD-34): ретенция done/dec старше Q_RETENTION_DAYS -> архив (bot-узел) + удаление ---
    # ПОСЛЕ wait-clamp (ретенция не должна мешать пересчёту ожиданий); лимит 20/цикл; при сбое заказ остаётся.
    if _retention_sweep(orders, keys, now_ms, drv_raw, seen=seen, asg=asg):
        state_changed = True

    # --- 10) финализация: asg только по открытым заказам; сохраняем состояние ---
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
        save_qstate(now_ms)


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
    """Один цикл раздачи под STATE_LOCK. v156-fix11: cycle-scope для TTL-кэша и инвентаря чтения (READ_STATS);
    lease проверяется в начале _poll_orders_locked (если чужой жив — цикл не выполняется, но healthz/webhook работают)."""
    with STATE_LOCK:
        cache_begin_cycle()
        _read_stats_begin()
        try:
            _poll_orders_locked()
        finally:
            cache_end_cycle()
            _read_stats_end()


def _poll_orders_locked():
    """v156 + fix10: один цикл раздачи. Одна точка now (cycle_now) на весь цикл; строгий settings (AUD-10);
    смена режима all<->queue (AUD-32); qstat-переходы для гео/wait-clamp; wm не скрывает open-заказы (AUD-25/26).
    v156-fix11: сначала lease (мульти-инстанс; Q_LEASE=0 — отключён); при чужом живом lease цикл не выполняется."""
    cycle_now = _q_now_ms()
    if not lease_tick(cycle_now):
        return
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
                if c > cycle_now + Q_COPY_MAX_FUTURE_MS:
                    log(f"Первый прогон: created {k}={c} в будущем (cycle_now={cycle_now}) — wm ограничен cycle_now")
                wm = max(wm, min(c, cycle_now))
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
    # ---- new_keys: AUD-25/26 — незавершённые open-заказы НЕ отбрасываем по created<=wm;
    #      закрытые (done/dec) — по wm, как раньше; без created — консервативно пропускаем (seen). ----
    new_keys = []
    skip_no_created = []
    for k in sorted(keys - seen):
        o = orders.get(k)
        c = _created(o)
        if c is None:
            if _is_open_order(o):
                log(f"Заказ {k}: нет created — в new_keys не беру (open подхватят free/undistributed без wm), помечаю seen")
            else:
                log(f"Заказ {k}: нет created — пропускаю (консервативно)")
            skip_no_created.append(k)
            continue
        if c > cycle_now + Q_COPY_MAX_FUTURE_MS:
            log(f"Заказ {k}: created={c} в будущем (cycle_now={cycle_now}) — wm ограничу cycle_now, заказ не теряю")
        if _is_open_order(o):
            new_keys.append((k, c))     # even if c <= wm: часы диспетчера/моста не должны скрывать open-заказ
        elif c > wm:
            new_keys.append((k, c))
    # ---- строгий режим раздачи (AUD-10): ошибка/пусто/невалидный dispatchMode -> цикл пропущен, ничего не сбрасываем ----
    _qcfg, _qerr, _qraw = read_dispatch_settings()
    if _qcfg is None:
        return
    mode = _qcfg["mode"]
    if skip_no_created:
        seen.update(skip_no_created)
        ST["seen"] = sorted(seen)[-SEEN_LIMIT:]
        save_state(ST)
    # ---- AUD-32: смена режима all<->queue / остатки предложений другого режима ----
    qst_view = ST.get("qst") if isinstance(ST.get("qst"), dict) else {}
    props_view = qst_view.get("proposals") if isinstance(qst_view.get("proposals"), dict) else {}
    last_mode = ST.get("lastMode")
    if last_mode not in ("all", "queue"):
        last_mode = None
    prev_guess = last_mode or _infer_prev_mode(orders, keys, qst_view)
    need_cleanup = bool(last_mode and last_mode != mode)
    if not need_cleanup:
        if mode == "all":
            if props_view:
                need_cleanup = True
            else:
                for k in keys:
                    o = orders.get(k)
                    off = o.get("offer") if isinstance(o, dict) else None
                    if _is_open_order(o) and isinstance(off, dict) and str(off.get("kind") or "") != Q_ALL_KIND:
                        need_cleanup = True
                        break
        else:
            for k in keys:
                o = orders.get(k)
                off = o.get("offer") if isinstance(o, dict) else None
                if _is_open_order(o) and isinstance(off, dict) and str(off.get("kind") or "") == Q_ALL_KIND:
                    need_cleanup = True
                    break
    if need_cleanup:
        drv_mode = None
        try:
            drv_mode = fb_get("taxi_rozh/drv")
        except FbError as e:
            log(f"смена режима: drv не прочитан (копии почистятся в цикле режима): {e}")
        removed, _mchanged = _cleanup_mode_offers(orders, keys, mode, cycle_now, drv_raw=drv_mode)
        if prev_guess and prev_guess != mode:
            log(f"режим сменился {prev_guess}→{mode}, снято {removed} предложений")
        elif removed:
            log(f"режим {mode}: снято остатков предложений другого режима: {removed}")
    ST["lastMode"] = mode
    # ---- qstat: события done (гео) и переходы open->done/dec (wait-clamp) ----
    done_events, closed_keys = _track_qstat(orders, keys)
    if mode == "queue":
        _queue_poll_locked(orders, keys, seen, wm, new_keys, _qcfg, cycle_now=cycle_now,
                           done_events=done_events, closed_keys=closed_keys)
        return
    _all_poll_locked(orders, keys, seen, wm, new_keys, cycle_now, done_events=done_events, closed_keys=closed_keys)


def _all_poll_locked(orders, keys, seen, wm, new_keys, cycle_now, done_events=None, closed_keys=None):
    """v156-fix10 (AUD-09/23/24/25/26/31/32 + B-6/B-7/B-10/B-15): режим «Всем сразу» через копии/offer.
    Для open new без drvId: каждому ok+onShift водителю — копия заказа с 6-ключевым offer kind='all' (until=0, timeout=0)
    + broadcast-дескриптор в master.offer {kind:'all', at, until:0, forced:false, timeout:0, targets:[...], excluded:[...]}.
    Первый принявший (копия acc/way/done; порядок — разумный accT/statusT, при равенстве — targets) становится
    победителем: master.drvId/status/прогресс/waits (doneT/onCloseT=cycle_now), master.offer=null, копии проигравших
    удаляются, offer в копии победителя остаётся (v8: водитель не может сменить offer в копии). Отказ — excluded +
    rejectedBy, копия удаляется. Ручное назначение снимает broadcast; ручные назначения без offer сохраняются.
    Лимит Q_ACTIVE_OFFERS_MAX активных предложений (all/queue) — сверх лимита заказ ждёт без seen/wm. WAIT-CLAMP на
    terminal master и terminal-копиях назначенного водителя; чистка фантомных копий. Легаси-рассылка MAX/push
    сохранена для случая, когда целей-приложений нет (drivers/drv не прочитаны/нет uid) — старые all-тесты."""
    now_ms = int(cycle_now)
    # ---------------- 0) чтения/кэши ----------------
    tu_box = {"v": None, "ok": False, "tried": False}

    def _load_tu(why=""):
        if tu_box["tried"]:
            return tu_box["v"] if tu_box["ok"] else None
        tu_box["tried"] = True
        try:
            tu_box["v"] = read_cache_get("taxi_users")   # v156-fix11: TTL-кэш (AUD-34)
            tu_box["ok"] = True
        except FbError as e:
            log(f"рассылка: taxi_users не прочитан (статусы водителей не проверены): {e}")
            tu_box["v"] = None
            tu_box["ok"] = False
        return tu_box["v"] if tu_box["ok"] else None

    try:
        drivers_raw = read_cache_get("taxi_rozh/drivers")
    except FbError as e:
        log(f"рассылка: drivers не прочитан (цели all не определены / статусы ручных водителей не проверены): {e}")
        drivers_raw = None
    try:
        drv_raw = read_cache_get("taxi_rozh/drv")
    except FbError as e:
        log(f"рассылка: drv не прочитан (onShift/копии не проверены): {e}")
        drv_raw = None
    cand_uids = [str(d.get("uid")) for d in _q_drivers_list(drivers_raw) if isinstance(d, dict) and d.get("uid")]
    if cand_uids:
        _load_tu("members")
    drv_src = drv_raw if _q_drv_has_me(drv_raw) else None
    tu0 = tu_box["v"] if tu_box["ok"] else None
    members = _q_members(tu0, drivers_raw, drv_src)
    members_ok = _q_members(tu0, drivers_raw, drv_src, only_shift=False)
    n_ok = len(members_ok)
    drv_all_ok = bool(drv_src is not None)
    # fix11 (AUD-27/28): target-режим (в drivers есть uid-водители) требует проверенных taxi_users И taxi_rozh/drv:
    # без любого из снимков не создаём/не двигаем broadcast и не шлём (fail-closed), заказ ждёт следующий цикл.
    targets_unverified = bool(cand_uids) and (not drv_all_ok or not tu_box["ok"])
    tu = tu0
    drv_by_uid, drv_by_max = drv_status_skip(tu0) if tu_box["ok"] else ({}, {})
    drv_paused = _drv_paused_map(drivers_raw) if drivers_raw is not None else None
    if fcm_enabled():
        _load_tu("push")
        tu0 = tu = tu_box["v"] if tu_box["ok"] else None
        drv_by_uid, drv_by_max = drv_status_skip(tu0) if tu_box["ok"] else ({}, {})
        push_tokens = collect_push_tokens(tu0)
        if new_keys and not push_tokens:
            push_no_subs_notice()   # v153-fix1 (F2.1) / fix10: новые заказы есть, а push-подписок нет — строка в лог (троттлинг час)
    else:
        push_tokens = []

    def _paused(t_):
        if not t_:
            return True
        if drv_by_uid.get(str(t_)) in DRV_SKIP_STATUS:
            return True
        if isinstance(drv_paused, dict) and drv_paused.get(str(t_)):
            return True
        return False

    asg = ST.get("asg")
    if not isinstance(asg, dict):
        asg = {}
    ST["asg"] = asg
    asg_before = dict(asg)
    state_changed = False
    delivered = 0

    def _drv(o_):
        d_ = o_.get("drvId") if isinstance(o_, dict) else None
        return "" if d_ in (None, "") else str(d_)

    # ---------------- 0b) чистка фантомов + terminal-копии назначенного водителя (AUD-04/24/25) ----------------
    _cleanup_stale_copies(orders, drv_raw)
    _promote_assigned_terminal_copies(orders, keys, drv_raw, now_ms)

    # ---------------- 1) asg baseline/events (без уведомлений для baseline) ----------------
    for k in keys:
        o = orders.get(k)
        # baseline только для назначенных (drvId): free-заказы без asg могли быть просто «увидены» bootstrap'ом/рестартом —
        # их НЕ рассылаем повторно (bootstrap/seen дедуп), пока мост сам не предложит/освободит заказ (asg[k]='')
        if k not in asg and k in seen and _is_open_order(o) and _drv(o):
            asg[k] = _drv(o)
    asg_events = []
    for k in sorted(keys):
        o = orders.get(k)
        if not _is_open_order(o):
            continue
        if k in asg:
            nd = _drv(o)
            od = str(asg.get(k) or "")
            if od != nd:
                asg_events.append((k, od, nd))
    # новое ручное назначение (asg сменился) — чистим старый отказ цели и обеспечиваем копию без offer (B-10)
    for k, od, nd in asg_events:
        if nd:
            o = orders.get(k)
            if _is_open_order(o):
                _clear_target_rejection(k, o, nd, drv_raw, now_ms)
                _ensure_manual_copy(k, o, nd, drv_raw, now_ms, offer_none=True)

    # ---------------- 2) уведомления MAX/push только успешно записанным targets ----------------
    def _notify_all_targets(k, o, target_uids):
        """all: MAX/push только целям, которым копия записана (без unbound-чатов). -> (max_sent, push_sent)"""
        tset = set(str(x) for x in target_uids)
        if not tset:
            return 0, 0
        chats_all = ST.get("chats") or {}
        active = {u: c for u, c in chats_all.items() if isinstance(c, dict) and not c.get("muted")}
        if active:
            _load_tu("notify")
        tu2 = tu_box["v"] if tu_box["ok"] else None
        by_uid, by_max = drv_status_skip(tu2) if tu_box["ok"] else ({}, {})
        keep = {}
        for ck, c in active.items():
            uid_c = str(c.get("uid") or "")
            if uid_c not in tset:
                continue
            if drv_chat_skipped(ck, by_uid, by_max):
                continue
            sk, _why = max_link_skip(chats_all, ck, tu2, drv_paused)
            if sk:
                continue
            if not _q_chat_onshift(chats_all, ck, drv_src):
                continue
            keep[ck] = c
        text = fmt_order(k, o)
        ms = 0
        for ck in keep:
            ok_sent = False
            for attempt in range(SEND_RETRY):
                try:
                    r = max_send(ck, text)
                except Exception as e:
                    log(f"MAX {ck}: ошибка отправки: {e!r}")
                    r = None
                if isinstance(r, dict):
                    ok_sent = True
                    break
                if attempt + 1 < SEND_RETRY:
                    time.sleep(SEND_PAUSE)
            if ok_sent:
                ms += 1
            time.sleep(SEND_PAUSE)
        ps = 0
        ptok = [t for t in (push_tokens or []) if str(t[0]) in tset]
        ptok = _q_filter_push_tokens(ptok, drv_src)
        if ptok:
            try:
                ps = send_order_pushes(k, o, ptok)[0]
            except Exception as e:
                log(f"push {k}: ошибка: {e!r}")
        if keep and ms == 0:
            _delivery_fail_alert(k, "order_all", "MAX", f"targets-чатов {len(keep)}, попыток на чат {SEND_RETRY}")
        if ptok and ps == 0:
            _delivery_fail_alert(k, "order_all", "push", f"токенов {len(ptok)}")
        log(f"Заказ {k}: all-рассылка MAX {ms}/{len(keep)}" + (f", push {ps}" if ptok else "")
            + f" (только targets: {','.join(sorted(tset))}; чатов без привязки/не в targets не уведомляем)")
        return ms, ps

    def _legacy_broadcast(k, o, exclude_uid=None):
        """Легаси all-рассылка (когда в drivers нет uid-водителей — нет «целей-приложений»).
        v156-fix11 (AUD-27/28): MAX — ТОЛЬКО чатам с валидной привязкой владения (max_link_skip fail-closed) и
        onShift=true (drv прочитан; _q_chat_onshift fail-closed, чат без uid — не шлём); push — только onShift-
        водителям (drv прочитан; без drv — fail-closed). Возвращает (sent, push_sent, nkeep, noshift, ptok, n_unverified);
        n_unverified — сколько чатов не удалось проверить (taxi_users/drv не прочитаны) -> заказ не помечаем seen."""
        nonlocal delivered
        chats_all_src = ST.get("chats") or {}
        active = {u: c for u, c in chats_all_src.items() if not (isinstance(c, dict) and c.get("muted"))}
        linked = [str(c.get("uid")) for c in active.values() if isinstance(c, dict) and c.get("uid")]
        if active or linked or drv_all_ok or fcm_enabled():
            _load_tu("broadcast")
        tu2 = tu_box["v"] if tu_box["ok"] else None
        by_uid, by_max = drv_status_skip(tu2) if tu_box["ok"] else ({}, {})
        noshift = bool(drv_all_ok and tu_box["ok"] and _q_onshift_ok_count(tu2, drv_raw) == 0)
        keep = {}
        n_link = n_shift = n_unverified = 0
        for u_, c_ in active.items():
            if exclude_uid is not None and (str(u_) == str(exclude_uid) or str((c_ or {}).get("uid") or "") == str(exclude_uid)):
                continue
            if drv_chat_skipped(u_, by_uid, by_max):
                continue
            if not tu_box["ok"] and isinstance(c_, dict) and c_.get("uid"):
                n_unverified += 1        # taxi_users не прочитан — привязку проверить нельзя (fail-closed)
                continue
            sk, _why = max_link_skip(chats_all_src, u_, tu2, drv_paused)
            if sk:
                n_link += 1
                continue
            if not _q_chat_onshift(chats_all_src, u_, drv_raw):
                if _q_drv_has_me(drv_raw):
                    n_shift += 1
                else:
                    n_unverified += 1    # drv не прочитан/без me — onShift не подтверждён (fail-closed)
                continue
            keep[u_] = c_
        if exclude_uid is None and len(keep) < len(active):
            log(f"Заказ {k}: снятые с линии/отстранённые/без валидной привязки пропущены: {len(active) - len(keep)}"
                + (f" (по привязке MAX/статусу: {n_link})" if n_link else "")
                + (f" (не на смене: {n_shift})" if n_shift else "")
                + (f" (не проверено: {n_unverified})" if n_unverified else ""))
        if (not tu_box["ok"] and fcm_enabled()) or ((push_tokens or []) and drv_src is None):
            # push-получателей проверить нельзя (taxi_users или taxi_rozh/drv не прочитаны) -> заказ не теряем
            n_unverified += 1
        if noshift:
            keep = {}
        text = fmt_order(k, o)
        ms = 0
        for uid in keep:
            ok_sent = False
            for attempt in range(SEND_RETRY):
                try:
                    r = max_send(uid, text)
                except Exception as e:
                    log(f"MAX {uid}: ошибка отправки: {e!r}")
                    r = None
                if isinstance(r, dict):
                    ok_sent = True
                    break
                if attempt + 1 < SEND_RETRY:
                    time.sleep(SEND_PAUSE)
            if ok_sent:
                ms += 1
            time.sleep(SEND_PAUSE)
        ps = 0
        ptok = _q_filter_push_tokens(push_tokens or [], drv_src)
        if exclude_uid is not None:
            ptok = [t for t in ptok if str(t[0]) != str(exclude_uid)]
            keep = {u: c for u, c in keep.items() if str(u) != str(exclude_uid)}
        if ptok and not noshift:
            try:
                ps = send_order_pushes(k, o, ptok)[0]
            except Exception as e:
                log(f"push {k}: ошибка: {e!r}")
        delivered += ms + ps
        if exclude_uid is None:
            log(f"Заказ {k}: разослан {ms}/{len(keep)} водителям" + (f" (push {ps})" if ps else ""))
        else:
            log(f"Заказ {k}: после отказа {exclude_uid} разослан заново: MAX {ms}/{len(keep)}, push {ps}")
        if ms == 0 and keep and not noshift:
            _delivery_fail_alert(k, "order_all", "MAX", f"чатов {len(keep)}, попыток на чат {SEND_RETRY}")
        if ptok and ps == 0 and not noshift:
            _delivery_fail_alert(k, "order_all", "push", f"токенов {len(ptok)}")
        return ms, ps, len(keep), noshift, ptok, n_unverified

    # ---------------- 3) активные broadcast-заказы: принятие/отказ/выбывшие/сверка/новые onShift ----------------
    broadcast_keys = []
    for k in sorted(keys):
        o = orders.get(k)
        off = o.get("offer") if isinstance(o, dict) else None
        if _is_open_order(o) and isinstance(off, dict) and str(off.get("kind") or "") == Q_ALL_KIND:
            broadcast_keys.append(k)
    if broadcast_keys and (not drv_all_ok or targets_unverified):
        # fix11 (AUD-27): target-режим, а onShift/копии или валидность привязок не проверены (taxi_rozh/drv или
        # taxi_users не прочитан) — активные broadcast не трогаем (не снимаем цели/копии и не рассылаем) до
        # восстановления чтения; fail-closed.
        _lease_log_throttled("all:no-drv-active",
                             f"all: taxi_rozh/drv или taxi_users не прочитан — onShift/привязки не проверены; активные "
                             f"broadcast-заказы ({len(broadcast_keys)}) не обрабатываю до восстановления чтения (fail-closed)")
        broadcast_keys = []
    for k in broadcast_keys:
        o = orders.get(k)
        off0 = o.get("offer") if isinstance(o, dict) else None
        if not (isinstance(off0, dict) and str(off0.get("kind") or "") == Q_ALL_KIND):
            continue
        if k not in asg:
            # активный broadcast — заказ ведёт мост: фиксируем asg[k]='', чтобы после «все отказались»/рестарта
            # free-заказ не потерялся (free pass рассылает только заказы с asg)
            asg[k] = ""
            state_changed = True
        fresh = _read_order_fresh(k)
        if fresh is _UNSET:
            continue
        if fresh is None:
            _delete_copies_for_order(k, drv_raw, keep_uid=None, extra_uids=off0.get("targets"))
            orders.pop(k, None)
            log(f"Заказ {k}: удалён из master — broadcast снят, копии удалены")
            continue
        if not isinstance(fresh, dict):
            continue
        orders[k] = fresh
        off = fresh.get("offer") if isinstance(fresh.get("offer"), dict) else off0
        if _drv(fresh):
            # ручное назначение во время broadcast (master.drvId задан в обход offer)
            target = _drv(fresh)
            targets = [str(x) for x in (off.get("targets") or []) if x not in (None, "")]
            if not _order_write(f"taxi_rozh/orders/{k}", {"offer": None}):
                continue
            f2 = dict(fresh)
            f2.pop("offer", None)
            orders[k] = f2
            _clear_target_rejection(k, f2, target, drv_raw, now_ms)
            _ensure_manual_copy(k, f2, target, drv_raw, now_ms, offer_none=True)
            _delete_copies_for_order(k, drv_raw, keep_uid=target, extra_uids=targets)
            log(f"Заказ {k}: ручное назначение {target} во время broadcast — broadcast снят, лишние копии удалены, offer убран")
            continue
        if not _is_open_order(fresh):
            if isinstance(fresh.get("offer"), dict):
                if _order_write(f"taxi_rozh/orders/{k}", {"offer": None}):
                    fresh.pop("offer", None)
                    orders[k] = fresh
            _delete_copies_for_order(k, drv_raw, keep_uid=None, extra_uids=off.get("targets"))
            log(f"Заказ {k}: закрыт ({str(fresh.get('status') or '')}) — broadcast снят, копии удалены")
            continue
        if not (isinstance(fresh.get("offer"), dict) and str(fresh["offer"].get("kind") or "") == Q_ALL_KIND):
            # offer снят кем-то ещё — broadcast не активен
            _delete_copies_for_order(k, drv_raw, keep_uid=None, extra_uids=off.get("targets"))
            log(f"Заказ {k}: broadcast-offer исчез — копии удалены, заказ свободен")
            continue
        off = fresh["offer"]
        targets = [str(x) for x in (off.get("targets") or []) if x not in (None, "")]
        targets = list(dict.fromkeys(targets))
        excl_map = fresh.get("allExcluded") if isinstance(fresh.get("allExcluded"), dict) else {}
        excluded = set(str(x) for x in excl_map.keys())
        for x in (off.get("excluded") or []):
            excluded.add(str(x))
        # --- 3a) принятие: ищем копии acc/way/done среди targets; победитель детерминированно ---
        cands = []
        for idx, u in enumerate(targets):
            cp = _copy_from_drv_raw(drv_raw, u, k)
            if not isinstance(cp, dict):
                continue
            cst = str(cp.get("status") or "")
            if cst in ("acc", "way", "done"):
                ts_list = []
                for f in ("accT", "statusT"):
                    tv = _sane_client_ts(cp.get(f), now_ms)
                    if tv is not None:
                        ts_list.append(tv)
                t_est = min(ts_list) if ts_list else None
                cands.append((t_est is None, t_est or 0, idx, u, cst, cp))
        if cands:
            cands.sort(key=lambda x: (x[0], x[1], x[2]))
            _inv, _te, _idx, winner, cst_w, cp_w = cands[0]
            if _drv(fresh) or not _is_open_order(fresh) or not (isinstance(fresh.get("offer"), dict) and str(fresh["offer"].get("kind") or "") == Q_ALL_KIND):
                continue   # master изменился, пока читали копии — решим на следующем цикле
            patch = {"drvId": winner, "offer": None}
            pp, warn, _cst = _progress_patch_from_copy(fresh, cp_w, winner, now_ms, include_drv=True)
            patch.update(pp)
            if warn:
                log(f"Заказ {k}: принятие {winner} — проигнорированы неразумные поля копии {sorted(set(warn))}")
            if not _order_write(f"taxi_rozh/orders/{k}", patch):
                log(f"Заказ {k}: принятие {winner} не записано в master — повтор на следующем цикле")
                continue
            o2 = dict(fresh)
            o2.update(patch)
            o2.pop("offer", None)
            orders[k] = o2
            asg[str(k)] = winner
            state_changed = True
            n_del = _delete_copies_for_order(k, drv_raw, keep_uid=winner, extra_uids=targets)
            extra = ""
            if len(cands) > 1:
                extra = "; гонка принятий: " + ", ".join(f"{x[3]}({x[4]})" for x in cands) + f" -> победитель {winner}"
            log(f"all: заказ {k} принял {winner} ({cst_w}); master.drvId={winner}, offer=null, снято {n_del} копий" + extra)
            if cst_w in ("done", "dec"):
                _wait_apply_terminal(k, o2, now_ms, winner)
            continue
        # --- 3b) отказы (маркер/копия rejectedBy/копия dec) — без сравнения с часами ---
        rej_new = []
        for u in targets:
            if u in excluded:
                continue
            marker = _rej_marker_from_drv_raw(drv_raw, u, k)
            cp = _copy_from_drv_raw(drv_raw, u, k)
            raw_rej = None
            if marker is not None:
                raw_rej = marker
            elif isinstance(cp, dict) and isinstance(cp.get("rejectedBy"), dict) and u in cp["rejectedBy"]:
                raw_rej = cp["rejectedBy"][u]
            elif isinstance(cp, dict) and str(cp.get("status") or "") == "dec":
                raw_rej = now_ms   # dec в broadcast-копии без назначения = отказ
            if raw_rej is None:
                continue
            rej_new.append((u, _rej_ts(raw_rej, now_ms)))
        if rej_new:
            rb = dict(fresh.get("rejectedBy") or {}) if isinstance(fresh.get("rejectedBy"), dict) else {}
            for u, ts in rej_new:
                rb[u] = ts
                excl_map[u] = ts
            excluded = set(str(x) for x in excl_map.keys())
            new_targets = [u for u in targets if u not in excluded]
            desc2 = dict(off)
            desc2["targets"] = new_targets
            desc2["excluded"] = sorted(excluded)
            patch = {"rejectedBy": rb, "allExcluded": excl_map if excl_map else None,
                     "offer": desc2 if new_targets else None}
            # rejectedBy/allExcluded только растут -> merge_maps: они уходят в общий PATCH; broadcast-offer
            # (targets/excluded) — отдельный PUT. Без новых targets (offer=None) вся операция = один PATCH.
            if not _order_write(f"taxi_rozh/orders/{k}", patch, merge_maps=True):
                log(f"Заказ {k}: отказ(ы) {[u for u, _ in rej_new]} не записаны в master — повтор на следующем цикле")
                continue
            f2 = dict(fresh)
            f2["rejectedBy"] = rb
            f2["allExcluded"] = excl_map
            if new_targets:
                f2["offer"] = desc2
            else:
                f2.pop("offer", None)
            orders[k] = f2
            fresh = f2
            off = desc2 if new_targets else None
            for u, ts in rej_new:
                _put_retry(f"taxi_rozh/drv/{u}/rej/{k}", None)
                _put_retry(f"taxi_rozh/drv/{u}/orders/{k}", None)
            log(f"all: заказ {k} — отказ(ы): {', '.join(u for u, _ in rej_new)}; исключены; targets осталось {len(new_targets)}")
            targets = new_targets
            if not new_targets:
                log(f"all: заказ {k} — все отказались/выбыли; offer снят, заказ свободен (drvId=null)")
                if k in asg and str(asg.get(k) or "") != "":
                    asg[k] = ""
                    state_changed = True
                continue
        # --- 3c) выбывшие (offShift/paused/fired) и новые onShift-водители ---
        keep_targets = []
        dropped = []
        for u in targets:
            if u in members and not _paused(u):
                keep_targets.append(u)
            else:
                dropped.append(u)
        if dropped:
            for u in dropped:
                _put_retry(f"taxi_rozh/drv/{u}/orders/{k}", None)
            log(f"all: заказ {k} — выбыли/не на линии: {', '.join(dropped)}; копии сняты")
        add_targets = [u for u in members if u not in keep_targets and u not in excluded]
        # --- 3d) сверка копий существующих targets по свежему master (PATCH только полей заказа) ---
        bat = _sane_client_ts(off.get("at"), now_ms, max_age_ms=None) or now_ms
        synced_ok = set()
        for u in keep_targets:
            cp = _copy_from_drv_raw(drv_raw, u, k)
            if not isinstance(cp, dict) or str(cp.get("drvId") or "") != u:
                # восстановить отсутствующую/битую копию по master (без уведомления)
                cpn = _order_copy_from_master(fresh, u, _offer_copy_6(u, bat, 0, False, Q_ALL_KIND, 0), status_override="new", fresh_new=True)
                if _put_retry(f"taxi_rozh/drv/{u}/orders/{k}", cpn):
                    synced_ok.add(u)
                else:
                    log(f"all: заказ {k} — копия {u} не восстановлена (повтор на следующем цикле)")
                continue
            patch = {}
            for f in Q_COPY_SYNC_FIELDS:
                if f == "drvId":
                    continue
                if f in fresh and cp.get(f) != fresh.get(f):
                    patch[f] = _deep(fresh.get(f))
            co = cp.get("offer")
            need_offer = not (isinstance(co, dict) and str(co.get("uid") or "") == u
                              and str(co.get("kind") or "") == Q_ALL_KIND)
            if need_offer:
                patch["offer"] = _offer_copy_6(u, bat, 0, False, Q_ALL_KIND, 0)
            if patch:
                if _patch_retry(f"taxi_rozh/drv/{u}/orders/{k}", patch):
                    synced_ok.add(u)
                else:
                    log(f"all: заказ {k} — сверка копии {u} не удалась (повтор на следующем цикле)")
            else:
                synced_ok.add(u)
        # --- 3e) комментарий: синхронизируем только если master.comment реально изменился с прошлой синхронизации ---
        mcomment = fresh.get("comment") if isinstance(fresh.get("comment"), str) and fresh.get("comment") != "" else None
        desc_new = dict(off)
        desc_new["kind"] = Q_ALL_KIND
        desc_new["at"] = bat
        desc_new["until"] = 0
        desc_new["forced"] = False
        desc_new["timeout"] = 0
        desc_new["excluded"] = sorted(excluded)
        # v156-fix10 (уточнение lead): синхронизируем и ОЧИСТКУ comment: prev_sync != mcomment, включая None/''.
        # Первая фиксация (descriptor без syncComment): запоминаем текущий master.comment (даже None), не патчим копии.
        prev_sync = off.get("syncComment", None)
        if prev_sync == "":
            prev_sync = None
        desc_new["syncComment"] = prev_sync
        if prev_sync != mcomment:
            comment_patch = {"comment": mcomment}   # mcomment None -> удалить comment в копии (не оставлять старый)
            all_ok = True
            for u in list(synced_ok):
                cpc = _copy_from_drv_raw(drv_raw, u, k)
                if cpc is None:
                    continue   # восстановленная/новая копия уже с актуальным comment
                cur = cpc.get("comment")
                cur_n = cur if isinstance(cur, str) and cur != "" else None
                # копии с «водительским» своим comment (не равным прежнему syncComment) НЕ затираем
                if cur_n is not None and cur_n != prev_sync:
                    continue
                if not _patch_retry(f"taxi_rozh/drv/{u}/orders/{k}", comment_patch):
                    synced_ok.discard(u)
                    all_ok = False
                    log(f"all: заказ {k} — comment не обновлён в копии {u}")
            desc_new["syncComment"] = mcomment if all_ok else prev_sync
        elif prev_sync is not None:
            desc_new["syncComment"] = prev_sync
        # --- 3f) новые onShift-водители: копия + offer (at=broadcast at), уведомляем только их ---
        added = []
        added_notify = []
        for u in add_targets:
            cpn = _order_copy_from_master(fresh, u, _offer_copy_6(u, bat, 0, False, Q_ALL_KIND, 0), status_override="new", fresh_new=True)
            if _put_retry(f"taxi_rozh/drv/{u}/orders/{k}", cpn):
                added.append(u)
                added_notify.append(u)
            else:
                log(f"all: заказ {k} — копия новому водителю {u} не записана (не добавляю в targets, повтор на след. цикле)")
        # восстановленные копии (synced_ok) — targets остаются; added — добавляются
        final_targets = list(keep_targets) + list(added)
        desc_new["targets"] = final_targets
        if not final_targets:
            # все выбыли/отказались — offer снимаем, заказ свободен; allExcluded сохраняем для новых onShift
            patch = {"offer": None}
            if excl_map:
                patch["allExcluded"] = excl_map
            if not _order_write(f"taxi_rozh/orders/{k}", patch, merge_maps=True):
                continue
            f2 = dict(fresh)
            f2.pop("offer", None)
            orders[k] = f2
            log(f"all: заказ {k} — целей не осталось (выбыли/отказались); offer снят, заказ свободен (drvId=null)")
            if k in asg and str(asg.get(k) or "") != "":
                asg[k] = ""
                state_changed = True
            continue
        desc_changed = (final_targets != targets) or (sorted(excluded) != sorted(set(str(x) for x in (off.get("excluded") or []))))
        # syncComment: если изменился — desc_changed; также если added non-empty
        if desc_new.get("syncComment") != off.get("syncComment"):
            desc_changed = True
        master_patch = {}
        if desc_changed or added:
            master_patch["offer"] = desc_new
        if excl_map and fresh.get("allExcluded") != excl_map:
            master_patch["allExcluded"] = excl_map
        if master_patch:
            if not _order_write(f"taxi_rozh/orders/{k}", master_patch):
                # откат только что созданных копий новых targets (чтобы не оставить фантомы)
                for u in added:
                    _put_retry(f"taxi_rozh/drv/{u}/orders/{k}", None)
                log(f"all: заказ {k} — обновление broadcast-дескриптора не удалось; новые targets откатаны")
                continue
            f2 = dict(fresh)
            if "offer" in master_patch:
                f2["offer"] = desc_new
            if "allExcluded" in master_patch:
                f2["allExcluded"] = excl_map
            orders[k] = f2
            if added:
                log(f"all: заказ {k} — в активный broadcast добавлены onShift-водители: {', '.join(added)} (targets={len(final_targets)})")
        if added_notify:
            try:
                ms, ps = _notify_all_targets(k, orders.get(k) or fresh, added_notify)
                delivered += ms + ps
            except Exception as e:
                log(f"all: заказ {k} — ошибка уведомлений новым targets (копии/offer сохранены): {e!r}")
        # сброс локального счётчика принятия: если никто не принял — ничего не двигаем

    # ---------------- 4) отказ от ручного назначения в all (заказ с drvId, без broadcast) ----------------
    manual_rejected = []
    for k in sorted(keys):
        o = orders.get(k)
        if not _is_open_order(o):
            continue
        if str(o.get("status") or "") != "new":
            continue
        d_ = _drv(o)
        if not d_:
            continue
        if isinstance(o.get("offer"), dict):
            continue   # активный broadcast обработан выше
        if k not in asg or str(asg.get(k) or "") != d_:
            continue   # новое/сменившееся назначение обрабатывается после очистки старого отказа
        marker = _rej_marker_from_drv_raw(drv_raw, d_, k)
        cp = _copy_from_drv_raw(drv_raw, d_, k)
        raw_rej = None
        if marker is not None:
            raw_rej = marker
        elif isinstance(cp, dict) and isinstance(cp.get("rejectedBy"), dict) and d_ in cp["rejectedBy"]:
            raw_rej = cp["rejectedBy"][d_]
        if raw_rej is None:
            continue
        fresh = _read_order_fresh(k)
        if fresh is _UNSET:
            continue
        if not isinstance(fresh, dict) or not _is_open_order(fresh):
            if isinstance(fresh, dict):
                orders[k] = fresh
            continue
        if _drv(fresh) != d_:
            orders[k] = fresh
            continue
        ts = _rej_ts(raw_rej, now_ms)
        rb = dict(fresh.get("rejectedBy") or {}) if isinstance(fresh.get("rejectedBy"), dict) else {}
        rb[d_] = ts
        ae = dict(fresh.get("allExcluded") or {}) if isinstance(fresh.get("allExcluded"), dict) else {}
        ae[d_] = ts
        # rejectedBy/allExcluded здесь только ДОБАВЛЯЮТ ключ -> merge_maps: один PATCH на действие (fix11 п.8)
        if not _order_write(f"taxi_rozh/orders/{k}", {"rejectedBy": rb, "allExcluded": ae, "drvId": None, "offer": None},
                            merge_maps=True):
            log(f"Заказ {k}: отказ ручного назначения {d_} не записан — повтор на следующем цикле")
            continue
        _put_retry(f"taxi_rozh/drv/{d_}/rej/{k}", None)
        _put_retry(f"taxi_rozh/drv/{d_}/orders/{k}", None)
        o2 = dict(fresh)
        o2["rejectedBy"] = rb
        o2["allExcluded"] = ae
        o2["drvId"] = None
        o2.pop("offer", None)
        orders[k] = o2
        asg[k] = ""
        state_changed = True
        manual_rejected.append((k, d_))
        log(f"Заказ {k}: водитель {d_} отклонил ручное назначение (all) — назначение снято, заказ свободен; исключён из all-раздачи")
        if not members:
            # легаси-путь (нет целей-приложений): рассылаем подписчикам, кроме отказавшегося
            try:
                _legacy_broadcast(k, o2, exclude_uid=d_)
            except Exception as e:
                log(f"Заказ {k}: ошибка повторной рассылки после отказа: {e!r}")

    # ---------------- 5) helper: запуск нового all-broadcast (new-заказ или свободный seen-заказ) ----------------
    def _all_start_broadcast(k, o, excluded_map, is_new=True):
        """Создать all-broadcast: копии всем ok+onShift (кроме excluded), затем master.offer-дескриптор.
        Копии пишутся ДО master patch; при сбое любой копии/патча — rollback и состояние не двигаем.
        Лимит Q_ACTIVE_OFFERS_MAX. -> True (создан) | 'exists' (уже активен) | None (не создан/ждёт)"""
        nonlocal state_changed, delivered
        if not drv_all_ok or targets_unverified:
            # AUD-27 (fix11): target-режим без проверенного onShift/привязок — не создаём копии/offer и не шлём
            # (fail-closed); заказ не помечается seen/wm -> повторим, когда taxi_rozh/drv и taxi_users прочитаются.
            _lease_log_throttled("all:start-no-drv", f"all: taxi_rozh/drv или taxi_users не прочитан — onShift/привязки не проверены, broadcast заказа {k} отложен (fail-closed)")
            return None
        fresh = _read_order_fresh(k)
        if fresh is _UNSET:
            return None
        if not isinstance(fresh, dict) or not _is_open_order(fresh):
            if isinstance(fresh, dict):
                orders[k] = fresh
            return None
        if _drv(fresh):
            orders[k] = fresh
            return None
        if isinstance(fresh.get("offer"), dict):
            orders[k] = fresh
            return "exists"
        if str(fresh.get("status") or "") != "new":
            orders[k] = fresh
            return None
        if _active_offer_count(orders, keys) >= Q_ACTIVE_OFFERS_MAX:
            log(f"Раздача: лимит активных предложений ({Q_ACTIVE_OFFERS_MAX}) — заказ {k} ждёт свободного слота")
            return None
        excl = {str(x): (_int_or_none(excluded_map.get(x)) or now_ms) for x in (excluded_map or {})} \
            if isinstance(excluded_map, dict) else {}
        desired = [u for u in members if u not in excl]
        if not desired:
            if is_new or not excl:
                log(f"all: заказ {k} — нет доступных onShift-водителей (все исключены/не на линии); ждёт")
            return None
        offer_c = {"uid": "", "at": now_ms, "until": 0, "forced": False, "kind": Q_ALL_KIND, "timeout": 0}
        desc = {"kind": Q_ALL_KIND, "at": now_ms, "until": 0, "forced": False, "timeout": 0,
                "targets": list(desired), "excluded": sorted(excl.keys())}
        mcomment = fresh.get("comment") if isinstance(fresh.get("comment"), str) and fresh.get("comment") != "" else None
        desc["syncComment"] = mcomment   # всегда фиксируем (даже None), чтобы отличать «не менялся» от «очищен»
        created = []
        for u in desired:
            offer6 = _offer_copy_6(u, now_ms, 0, False, Q_ALL_KIND, 0)
            cpn = _order_copy_from_master(fresh, u, offer6, status_override="new", fresh_new=True)
            if not _put_retry(f"taxi_rozh/drv/{u}/orders/{k}", cpn):
                for uu in created:
                    _put_retry(f"taxi_rozh/drv/{uu}/orders/{k}", None)
                log(f"all: заказ {k} — копия {u} не записана; broadcast отменён (копии откатаны), повтор на следующем цикле")
                return None
            created.append(u)
        patch = {"offer": desc}
        if excl:
            patch["allExcluded"] = excl
        # allExcluded — только добавление ключей -> merge_maps (PATCH); broadcast-offer — отдельный PUT (targets/excluded)
        if not _order_write(f"taxi_rozh/orders/{k}", patch, merge_maps=True):
            for uu in created:
                _put_retry(f"taxi_rozh/drv/{uu}/orders/{k}", None)
            log(f"all: заказ {k} — master.offer не записан; broadcast отменён (копии откатаны)")
            return None
        f2 = dict(fresh)
        f2["offer"] = desc
        if excl:
            f2["allExcluded"] = excl
        orders[k] = f2
        if str(asg.get(k) or "") != "" or k not in asg:
            asg[str(k)] = ""
            state_changed = True
        log(f"all: предложено {len(desired)} водителям (заказ {k}): {', '.join(desired)}; без таймаута карусели (offer kind=all, until=0, timeout=0)")
        try:
            ms, ps = _notify_all_targets(k, f2, desired)
            delivered += ms + ps
        except Exception as e:
            log(f"all: заказ {k} — ошибка уведомлений MAX/push (копии/offer сохранены): {e!r}")
        return True

    # ---------------- 6) новые заказы ----------------
    new_keys_set = set(str(k) for k, _c in (new_keys or []))
    wm_blocked = False

    def _legacy_new_order(k, o, created):
        """Легаси-ветка нового заказа (нет целей-приложений): старые правила seen/wm/повторов."""
        nonlocal state_changed, wm_blocked, wm
        sent, push_sent, nkeep, noshift, ptok, n_unverified = _legacy_broadcast(k, o)
        if sent + push_sent > 0:
            seen.add(k)
            if not wm_blocked and created is not None:
                wm = max(wm, min(int(created), now_ms))
            state_changed = True
        elif targets_unverified or n_unverified > 0:
            # fix11: привязка/onShift не проверены (taxi_users или taxi_rozh/drv не прочитаны) — fail-closed,
            # заказ не теряем: не помечаем seen/wm, повторим на следующем цикле
            log(f"Заказ {k}: привязка/onShift не проверены (нет данных; чатов без проверки: {n_unverified}; "
                f"target-режим: {bool(cand_uids)}) — рассылка отложена (fail-closed), повтор на следующем цикле")
            wm_blocked = True
        elif noshift:
            log(f"Раздача: на линии никого — заказ {k} ждёт (всего ok: {_q_ok_user_count(tu0)})")
            wm_blocked = True
        elif ptok and any(t[3] not in (ST.get("fcmDead") or {}) for t in ptok):
            log(f"Заказ {k}: push не доставлен (временная ошибка) — повтор на следующем цикле")
            wm_blocked = True
        elif nkeep == 0:
            log("Новый заказ, но подписчиков пока нет — пропускаю")
            seen.add(k)
            if not wm_blocked and created is not None:
                wm = max(wm, min(int(created), now_ms))
            state_changed = True
        else:
            wm_blocked = True

    for k, created in (new_keys or []):
        o = orders.get(k)
        if not _is_open_order(o):
            if members:
                seen.add(k)
                if not wm_blocked and created is not None:
                    wm = max(wm, min(int(created), now_ms))
                state_changed = True
            else:
                _legacy_new_order(k, o, created)   # как раньше: new_keys рассылались и для закрытых (тесты wm/seen)
            continue
        d_ = _drv(o)
        if d_:
            _clear_target_rejection(k, o, d_, drv_raw, now_ms)
            _ensure_manual_copy(k, o, d_, drv_raw, now_ms, offer_none=True)
            if _paused(d_):
                log(f"Заказ {k}: назначен водителю {d_}, но он снят с линии/отстранён — уведомление не шлём")
                seen.add(k)
                asg[k] = d_
                if not wm_blocked and created is not None:
                    wm = max(wm, min(int(created), now_ms))
                state_changed = True
                continue
            sent1, failed1 = send_driver_notice(d_, assign_body_for(o), "order_assigned", k, tokens=push_tokens, taxi_users=tu)
            if sent1 > 0 or failed1 == 0:
                delivered += sent1
                seen.add(k)
                asg[k] = d_
                if not wm_blocked and created is not None:
                    wm = max(wm, min(int(created), now_ms))
                state_changed = True
            else:
                log(f"Заказ {k}: уведомление о назначении не доставлено (временная ошибка) — повтор на следующем цикле")
                wm_blocked = True
            continue
        if members:
            r = _all_start_broadcast(k, o, o.get("allExcluded") if isinstance(o.get("allExcluded"), dict) else {}, is_new=True)
            if r is True or r == "exists":
                seen.add(k)
                if not wm_blocked and created is not None:
                    wm = max(wm, min(int(created), now_ms))
                state_changed = True
            # иначе — не помечаем seen/wm (лимит/сбой/нет водителей) — повторим на следующем цикле
            continue
        _legacy_new_order(k, o, created)

    # новые заказы, обработанные рассылкой/пропуском -> в карту назначений (drvId пуст), как раньше
    for k, _c in (new_keys or []):
        if k in seen and k not in asg:
            asg[str(k)] = _drv(orders.get(k))
            state_changed = True

    # ---------------- 7) уведомления о переназначениях/назначениях/снятиях (asg_events) ----------------
    for k, od, nd in asg_events:
        o = orders.get(k)
        if not _is_open_order(o):
            continue
        committed = True
        if nd:
            if _paused(nd):
                log(f"Заказ {k}: переназначен водителю {nd}, но он снят с линии/отстранён — уведомление не шлём")
            else:
                sent1, failed1 = send_driver_notice(nd, assign_body_for(o), "order_assigned", k, tokens=push_tokens, taxi_users=tu)
                delivered += sent1
                if sent1 == 0 and failed1 > 0:
                    committed = False
        if od and od != nd:
            if _paused(od):
                pass
            else:
                sent2, failed2 = send_driver_notice(od, unassign_body_for(o), "order_unassigned", k, tokens=push_tokens, taxi_users=tu)
                delivered += sent2
                if sent2 == 0 and failed2 > 0:
                    committed = False
        if committed:
            if str(asg.get(k) or "") != str(nd or ""):
                asg[k] = nd
                state_changed = True
        else:
            log(f"Заказ {k}: уведомление о переназначении не доставлено (временная ошибка) — повтор на следующем цикле")

    # ---------------- 8) свободные seen-заказы (new, без drvId, без offer) — активный broadcast/повтор после всех отказов ----------------
    if members:
        for k in sorted(keys):
            if str(k) in new_keys_set:
                continue
            o = orders.get(k)
            if not _is_open_order(o) or str(o.get("status") or "") != "new":
                continue
            if _drv(o) or isinstance(o.get("offer"), dict):
                continue
            # только заказы, которые мост уже ведёт (asg[k] есть: был broadcast/очередь/ручное назначение/освобождение).
            # «увиденные» bootstrap'ом/рестартом free-заказы без asg не рассылаем (дедуп старых заказов).
            if k not in asg:
                continue
            ae = o.get("allExcluded") if isinstance(o.get("allExcluded"), dict) else {}
            r = _all_start_broadcast(k, o, ae, is_new=False)
            if r is True:
                state_changed = True
            if r == "exists":
                state_changed = True

    # ---------------- 9) wait-clamp terminal-master (переход + недавние) ----------------
    _wait_sweep(orders, keys, now_ms, closed_keys)

    # ---------------- 9b) v156-fix11 (AUD-34): ретенция done/dec -> архив (bot-узел) + удаление (≤20/цикл) ----------------
    if _retention_sweep(orders, keys, now_ms, drv_raw, seen=seen, asg=asg):
        state_changed = True

    # ---------------- 10) финализация asg/seen/wm ----------------
    fin = {}
    for k in keys:
        o = orders.get(k)
        if _is_open_order(o) and k in asg:
            fin[str(k)] = str(asg.get(k) or "")
    if fin != asg_before:
        ST["asg"] = fin
        state_changed = True
    if state_changed:
        ST["seen"] = sorted(seen)[-SEEN_LIMIT:]
        ST["wm"] = int(wm or 0)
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

# v156-fix11 (AUD-27/28): тексты ответов MAX и троттлинг инструкции
START_HINT_TEXT = "Отправь /start с кодом из приложения"
WELCOME_BOUND_TEXT = "Готово: MAX привязан к водителю. О новых заказах сообщу здесь 🚕"
ALREADY_BOUND_TEXT = "Этот чат уже привязан к этому водителю. О новых заказах сообщу здесь 🚕"
BIND_REFUSAL_TEXT = ("Не удалось привязать: код не подходит (нужен водитель со статусом ok). "
                     "Привязка не изменена. Отправь /start с кодом из приложения.")
BIND_RETRY_TEXT = ("Не удалось привязать: не удалось проверить код (база временно недоступна). "
                   "Старая привязка не изменена — попробуй /start ещё раз позже.")
HELP_TEXTS = ("начать", "привет", "/help", "помощь", "help")   # без uid: ответ-инструкция, подписку не создаём
_hint_last = {}   # чат -> time.time() последней инструкции (троттлинг HINT_THROTTLE_SEC)

def _send_start_hint(uid, source=""):
    """AUD-27: ответ-инструкция одной строкой «Отправь /start с кодом из приложения»; троттлинг HINT_THROTTLE_SEC
    на чат (не спамим). -> True, если сообщение отправлено."""
    u = safe_id_key(uid, "MAX chat id")   # C3: chat id — только безопасный (сырой не используется)
    if not u:
        return False
    now = time.time()
    last = _hint_last.get(u)
    if last is not None and (now - last) < HINT_THROTTLE_SEC:
        log(f"MAX инструкция {u}: троттлинг ({int(now - last)} с < {HINT_THROTTLE_SEC}) — не повторяю")
        return False
    _hint_last[u] = now
    if len(_hint_last) > 2048:
        for k in list(_hint_last.keys())[:512]:
            _hint_last.pop(k, None)
    r = max_send(u, START_HINT_TEXT)
    if not isinstance(r, dict):
        log(f"MAX инструкция до {u} не дошла (ответ пуст)")
    log(f"MAX инструкция ({source or 'hint'}) -> {u}: «{START_HINT_TEXT}»")
    return True

def _send_bind_result(uid, text):
    """Отправка сообщения об успехе/отказе привязки (явное действие пользователя — без троттлинга)."""
    u = safe_id_key(uid, "MAX chat id")   # C3: chat id — только безопасный
    if not u:
        return False
    r = max_send(u, text)
    if not isinstance(r, dict):
        log(f"MAX: сообщение привязки до {u} не дошло (ответ пуст)")
        return False
    return True

def _apply_bind(chat_id, target):
    """AUD-28: привязать чат к валидному uid. «Один чат = один uid»: старая привязка чата заменяется;
    «один uid = один чат»: с других чатов этот uid снимается (без удаления подписки). -> (old_uid, removed_chats)."""
    chat_id = safe_id_key(chat_id, "MAX chat id")   # C3: chat id/target — только безопасные
    target = safe_id_key(target, "uid водителя")
    if not chat_id or not target:
        return "", []
    chats = ST.setdefault("chats", {})
    ch = chats.setdefault(str(chat_id), {"t": int(time.time()), "muted": 0})
    old = str(ch.get("uid") or "")
    if old != target:
        ch["uid"] = target
    removed = []
    for ck, c in list(chats.items()):
        if str(ck) == str(chat_id):
            continue
        if isinstance(c, dict) and str(c.get("uid") or "") == target:
            c.pop("uid", None)
            removed.append(str(ck))
    return old, removed

def _subscribe(uid, source, payload=None):
    """Старт/привязка MAX-чата (AUD-27/28).
    - без payload: чат сохраняется как «ожидает привязки» (заказы НЕ получает — max_link_skip fail-closed),
      ответ — инструкция «Отправь /start с кодом из приложения» (троттлинг 60 с; /start без кода — всегда, но без повторов);
    - payload: принимается только uid водителя (role='drv', status='ok', не fired; ручные m… — отказ).
      Успех: старый uid чата снимается, дубли uid на других чатах снимаются, лог «чат X перепривязан с A на B»,
      ответ — одно сообщение об успехе (welcome не дублируется). Отказ: старая привязка НЕ меняется, ответ — отказ."""
    uid = safe_id_key(uid, "MAX chat/user id")   # C3: входящий chat/user id — только безопасный (fail-closed)
    if not uid:
        return
    chats = ST.setdefault("chats", {})
    ch = chats.get(uid)
    is_new = not isinstance(ch, dict)
    if is_new:
        chats[uid] = {"t": int(time.time()), "muted": 0}
        ch = chats[uid]
    elif ch.get("muted"):
        ch["muted"] = 0
        save_state(ST)
    if not payload:
        if is_new:
            save_state(ST)
            log(f"Новый подписчик ({source}): {uid} (без привязки — ожидает /start с кодом; заказы не получает)")
        else:
            log(f"Повторный «Старт» от {uid} — уже подписан" + ("" if ch.get("uid") else " (без привязки; инструкция)"))
        _send_start_hint(uid, source)
        return
    target, reason, why = _bind_max_link_detail(payload)
    if not target:
        # неудачная попытка: старую привязку НЕ меняем; понятный отказ (это явное действие — отвечаем всегда)
        if is_new:
            save_state(ST)
            log(f"Новый подписчик ({source}): {uid} (привязка отклонена: {reason}: {why}; без uid)")
        else:
            log(f"MAX привязка отклонена ({source}): чат {uid}, причина {reason} ({why}); старая привязка "
                f"{ch.get('uid') or '—'} сохранена; payload не распознан как водитель")
        _send_bind_result(uid, BIND_RETRY_TEXT if reason == "read" else BIND_REFUSAL_TEXT)
        return
    old, removed_other = _apply_bind(uid, target)
    save_state(ST)
    if old and old != target:
        log(f"MAX: чат {uid} перепривязан с {old} на {target}"
            + (f"; сняты дубли uid с чатов: {','.join(removed_other)}" if removed_other else ""))
    elif removed_other:
        log(f"MAX: чат {uid} привязан к {target}; сняты дубли uid с чатов: {','.join(removed_other)}")
    else:
        log(f"MAX привязан: {uid} -> {target}")
    if is_new:
        log(f"Новый подписчик ({source}): {uid} (привязан к водителю {target})")
    if old != target:
        _send_bind_result(uid, WELCOME_BOUND_TEXT)
    else:
        _send_bind_result(uid, ALREADY_BOUND_TEXT)

def _unsubscribe(uid, source):
    uid = safe_id_key(uid, "MAX chat/user id")   # C3: входящий chat/user id — только безопасный (fail-closed)
    if not uid:
        return
    if uid in ST["chats"]:
        del ST["chats"][uid]
        save_state(ST)
        log(f"Подписчик удалён ({source}): {uid}")

def _upd_id_ok(raw, what="MAX id"):
    """C3: id из входящего webhook (user/chat): -> (safe_id, ok). Непустой id, который санитайзер изменил
    или который содержит точку ('.', '..', любой '.' недопустим в ключах RTDB и не встречается в MAX id),
    НЕ используется: ok=False — апдейт игнорируется; сырое значение не логируется (только длина).
    Пусто/None -> ("", True)."""
    try:
        raw_s = "" if raw is None else str(raw)
    except Exception:
        raw_s = ""
    sid = safe_id(raw, 128)
    if sid != raw_s or "." in sid:
        log(f"MAX: {what} вне безопасного алфавита или содержит точку (длина {len(raw_s)}) — апдейт "
            f"проигнорирован, сырой id не используется")
        return "", False
    return sid, True

def _uid_from_upd(upd):
    """C3: id пользователя/чата из Update MAX (user.user_id -> chat_info.recipient.user_id -> chat_info.chat_id ->
    chat_id) — только безопасный; небезопасный -> "" (апдейт игнорируется)."""
    u = upd.get("user") or {}
    raw = None
    if isinstance(u, dict) and u.get("user_id"):
        raw = u["user_id"]
    if raw in (None, ""):
        ci = upd.get("chat_info") or {}
        if isinstance(ci, dict):
            rec = ci.get("recipient") or {}
            if isinstance(rec, dict) and rec.get("user_id"):
                raw = rec["user_id"]
            elif ci.get("chat_id"):
                raw = ci["chat_id"]
    if raw in (None, ""):
        raw = upd.get("chat_id")
    if not raw:
        raw = None
    sid, ok = _upd_id_ok(raw, "user/chat id")
    return sid if ok else ""

def handle_update(upd):
    """Обработка одного Update MAX (общая для поллинга /updates и webhook).
    v156-fix12 (C3): user/chat id и mid из webhook проходят safe_id ДО подписки/сравнений/логов; небезопасный id
    (который изменился бы санитайзером) -> апдейт игнорируется (сырое значение не используется и не логируется)."""
    if not isinstance(upd, dict):
        return
    with STATE_LOCK:
        ut = upd.get("update_type")
        if ut == "message_created":
            msg = upd.get("message") or {}
            if not isinstance(msg, dict):
                msg = {}
            sender = msg.get("sender") or {}
            raw_uid = sender.get("user_id") if isinstance(sender, dict) else None
            if not raw_uid:
                raw_uid = None
            uid, uid_ok = _upd_id_ok(raw_uid, "sender.user_id")
            if not uid_ok:
                return
            body = msg.get("body") if isinstance(msg.get("body"), dict) else {}
            raw_mid = body.get("mid") or msg.get("msg_id") or ""
            mid = safe_id(raw_mid, 256)
            if raw_mid not in (None, "") and mid != str(raw_mid):
                log("MAX: message mid вне безопасного алфавита — дедупликация по нему не ведётся")
                mid = ""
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
            elif uid and text in HELP_TEXTS:
                # v156-fix11 (AUD-27): «начать»/«привет»/«/help»/«помощь»/«help» — ответ-инструкция, без подписки (троттлинг)
                _send_start_hint(uid, "help")
                log(f"MAX: команда «{_sanitize_log_name(text, 20)}» от {uid} — ответ-инструкция (подписку не меняю)")
            elif uid and text in ("стоп", "/стоп", "/stop", "stop"):
                # v156-fix5 (P8): отписка текстом «стоп» (/стоп, /stop, stop, регистр любой) — только в своём чате
                _cid_raw = msg.get("chat_id")
                if _cid_raw in (None, "") and isinstance(msg.get("chat"), dict):
                    _cid_raw = msg["chat"].get("chat_id")
                if _cid_raw in (None, ""):
                    _cid = uid   # chat_id не указан — это личный диалог отправителя
                else:
                    _cid, _cid_ok = _upd_id_ok(_cid_raw, "message.chat_id")
                    if not _cid_ok:
                        _cid = ""
                if not _cid:
                    log(f"стоп-команда от {uid}: chat_id небезопасен — игнорирую")
                elif str(_cid) != str(uid):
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
WEBHOOK_STATS = {"received": 0, "processed": 0, "errors": 0, "bad_secret": 0, "bad_json": 0,
                 "rate_limited": 0, "too_large": 0, "timeouts": 0, "internal": 0, "ignored_max_down": 0,
                 "overloaded": 0}
_WEBHOOK_DOWN_LOG = {"t": 0.0}

# ---- v156-fix12 (C1) / fix13 (A1): ограничение одновременных webhook-запросов — ПУЛ УНИКАЛЬНЫХ ТОКЕНОВ ----
# Счётчик слотов не различает permits (двойной release раздувал лимит) — заменён реестром активных токенов:
# acquire() выдаёт уникальный объект _WebhookPermit; release(token) освобождает слот ТОЛЬКО если токен есть в реестре
# активных; повторный/чужой release -> предупреждение в лог (троттлинг WEBHOOK_BAD_RELEASE_LOG_SEC) и False; лимит не меняется.
_WEBHOOK_WORKERS_LOCK = threading.RLock()
_WEBHOOK_ACTIVE = {}            # token -> True: реестр выданных и ещё не освобождённых токенов
_WEBHOOK_PERMIT_SEQ = 0         # сквозной номер токена (для логов/отладки)
_WEBHOOK_RELEASE_STATS = {"ok": 0, "bad": 0}
_WEBHOOK_OVERLOAD_LOG = {"t": 0.0, "suppressed": 0, "logged": 0}
_WEBHOOK_BAD_RELEASE_LOG = {"t": 0.0, "suppressed": 0, "logged": 0}

class _WebhookPermit(object):
    """Уникальный токен-разрешение слота webhook (v156-fix13 A1). Равенство/хэш — по идентичности объекта."""
    __slots__ = ("id",)

    def __init__(self, pid):
        self.id = pid

    def __repr__(self):
        return "WebhookPermit#%s" % (self.id,)

def webhook_workers_reset(n=None):
    """A1/C1: безопасный сброс пула токенов webhook (тесты/диагностика). n=None — оставить текущий WEBHOOK_WORKERS_MAX;
    n — новый лимит (1..64; мусор -> 8, как Q_WEBHOOK_WORKERS_MAX). Очищает реестр активных токенов, окна троттлинга
    логов перегрузки/bad-release и счётчики release. -> WEBHOOK_WORKERS_MAX после сброса."""
    global WEBHOOK_WORKERS_MAX, _WEBHOOK_PERMIT_SEQ
    if n is not None:
        WEBHOOK_WORKERS_MAX = _parse_webhook_workers(n)
    with _WEBHOOK_WORKERS_LOCK:
        _WEBHOOK_ACTIVE.clear()
        _WEBHOOK_PERMIT_SEQ = 0
        _WEBHOOK_OVERLOAD_LOG.update(t=0.0, suppressed=0, logged=0)
        _WEBHOOK_BAD_RELEASE_LOG.update(t=0.0, suppressed=0, logged=0)
        _WEBHOOK_RELEASE_STATS.update(ok=0, bad=0)
    return WEBHOOK_WORKERS_MAX

def webhook_workers_acquire():
    """A1/C1: неблокирующий захват слота webhook. -> уникальный токен _WebhookPermit | None (все слоты заняты)."""
    global _WEBHOOK_PERMIT_SEQ
    with _WEBHOOK_WORKERS_LOCK:
        if len(_WEBHOOK_ACTIVE) >= int(WEBHOOK_WORKERS_MAX):
            return None
        _WEBHOOK_PERMIT_SEQ += 1
        tok = _WebhookPermit(_WEBHOOK_PERMIT_SEQ)
        _WEBHOOK_ACTIVE[tok] = True
        return tok

def webhook_workers_release(permit):
    """A1/C1: освобождение слота ТОЛЬКО для токена из реестра активных (владелец — тот, кому его выдал acquire).
    Успех -> True (слот свободен). None/повторный/чужой/неизвестный токен -> False, предупреждение в лог
    (троттлинг WEBHOOK_BAD_RELEASE_LOG_SEC) и счётчик bad; реестр/лимит НЕ меняются (лимит не раздувается)."""
    ok = False
    with _WEBHOOK_WORKERS_LOCK:
        if permit is not None:
            try:
                ok = _WEBHOOK_ACTIVE.pop(permit, None) is not None
            except Exception:
                ok = False
        if ok:
            _WEBHOOK_RELEASE_STATS["ok"] = int(_WEBHOOK_RELEASE_STATS.get("ok") or 0) + 1
        else:
            _WEBHOOK_RELEASE_STATS["bad"] = int(_WEBHOOK_RELEASE_STATS.get("bad") or 0) + 1
    if ok:
        return True
    _webhook_bad_release_log()
    return False

def _webhook_bad_release_log(now=None):
    """A1: троттлинг-лог «повторный/чужой release permit» — не чаще раза в WEBHOOK_BAD_RELEASE_LOG_SEC (10 с);
    значения/токены не пишутся. -> True, если строка реально записана; False — подавлено (suppressed)."""
    try:
        t = time.time() if now is None else float(now)
    except Exception:
        t = time.time()
    with _WEBHOOK_WORKERS_LOCK:
        last = float(_WEBHOOK_BAD_RELEASE_LOG.get("t") or 0.0)
        if last and 0 <= (t - last) < WEBHOOK_BAD_RELEASE_LOG_SEC:
            _WEBHOOK_BAD_RELEASE_LOG["suppressed"] = int(_WEBHOOK_BAD_RELEASE_LOG.get("suppressed") or 0) + 1
            return False
        sup = int(_WEBHOOK_BAD_RELEASE_LOG.get("suppressed") or 0)
        _WEBHOOK_BAD_RELEASE_LOG["t"] = t
        _WEBHOOK_BAD_RELEASE_LOG["suppressed"] = 0
        _WEBHOOK_BAD_RELEASE_LOG["logged"] = int(_WEBHOOK_BAD_RELEASE_LOG.get("logged") or 0) + 1
        n = len(_WEBHOOK_ACTIVE)
        mx = WEBHOOK_WORKERS_MAX
    log(f"webhook: повторный/чужой release permit — игнорирую (активных {n} из {mx}; лимит не меняется; "
        f"пропущено с прошлого лога: {sup})")
    return True

def _webhook_active_workers():
    """A1/C1: сколько слотов webhook занято сейчас (длина реестра активных токенов)."""
    try:
        with _WEBHOOK_WORKERS_LOCK:
            return len(_WEBHOOK_ACTIVE)
    except Exception:
        return 0

def webhook_overload_log(now=None):
    """C1: троттлинг-лог перегрузки webhook — не чаще раза в WEBHOOK_OVERLOAD_LOG_SEC (10 с); id/секреты не пишутся.
    -> True, если строка реально записана; False — подавлено (счётчик suppressed)."""
    try:
        t = time.time() if now is None else float(now)
    except Exception:
        t = time.time()
    with _WEBHOOK_WORKERS_LOCK:
        last = float(_WEBHOOK_OVERLOAD_LOG.get("t") or 0.0)
        if last and 0 <= (t - last) < WEBHOOK_OVERLOAD_LOG_SEC:
            _WEBHOOK_OVERLOAD_LOG["suppressed"] = int(_WEBHOOK_OVERLOAD_LOG.get("suppressed") or 0) + 1
            return False
        sup = int(_WEBHOOK_OVERLOAD_LOG.get("suppressed") or 0)
        _WEBHOOK_OVERLOAD_LOG["t"] = t
        _WEBHOOK_OVERLOAD_LOG["suppressed"] = 0
        _WEBHOOK_OVERLOAD_LOG["logged"] = int(_WEBHOOK_OVERLOAD_LOG.get("logged") or 0) + 1
        n = _webhook_active_workers()
        mx = WEBHOOK_WORKERS_MAX
    log(f"webhook 503: перегрузка (активных {n} из {mx}, Q_WEBHOOK_WORKERS_MAX={mx}; пропущено с прошлого лога: {sup})")
    return True

# v153-fix1 (F1): по документации MAX (dev.max.ru/docs-api/methods/POST/subscriptions, поле secret)
# секрет подписки передаётся в заголовке X-Max-Bot-Api-Secret каждого Webhook-запроса.
# v156-fix11 (AUD-30): секрет проверяется ДО чтения тела; источники — ТОЛЬКО заголовки X-Max-Bot-Api-Secret /
# X-Webhook-Secret и query ?secret=/?webhook_secret=. Поля тела secret/webhook_secret БОЛЬШЕ НЕ принимаются
# (тело при неверном/отсутствующем секрете не читается вообще). Любое совпадение (hmac.compare_digest) — 200.
WEBHOOK_SECRET_HEADERS = ("X-Max-Bot-Api-Secret", "X-Webhook-Secret")
WEBHOOK_SECRET_QUERY_KEYS = ("secret", "webhook_secret")
WEBHOOK_SECRET_BODY_KEYS = ()   # fix11: секрет из тела не принимаем (body-secret удалён)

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
    v156-fix11 (AUD-30): только (а) заголовок X-Max-Bot-Api-Secret (документировано MAX) / X-Webhook-Secret
    и (б) query ?secret= / ?webhook_secret=. Параметр body оставлен для совместимости и ИГНОРИРУЕТСЯ:
    секрет из тела не принимается (иначе тело пришлось бы читать до проверки секрета)."""
    res = []
    for hn in WEBHOOK_SECRET_HEADERS:
        v = _webhook_hget(headers, hn)
        if v:
            res.append(("заголовок " + hn, v))
    qv = webhook_secret_from_path(path)
    if qv:
        res.append(("query secret", qv))
    return res

def webhook_secret_match(headers, path, body):
    """-> (ok, [источники, где секрет вообще передан], источник совпавшего секрета или None).
    fix11: body не используется (см. webhook_secret_candidates) — вызывать ДО чтения тела."""
    srcs = []
    hit = None
    for src, val in webhook_secret_candidates(headers, path, body):
        srcs.append(src)
        if webhook_secret_ok(val):
            hit = src
    return (hit is not None), srcs, hit

def _sanitize_log_name(v, limit=60):
    """AUD-30: безопасное имя заголовка/query-ключа/JSON-ключа для лога: без управляющих символов и переводов
    строк (log injection), не длиннее limit. Значения не логируются никогда."""
    try:
        s = str(v)[:limit]
    except Exception:
        return "?"
    out = []
    for ch in s:
        o = ord(ch)
        if ch in "\r\n\t" or o < 32 or o == 127:
            out.append("?")
        else:
            out.append(ch)
    return "".join(out)

def webhook_diag(headers, path, body=None, raw_present=False, json_ok=False):
    """Безопасная диагностика отклонённого webhook: только ИМЕНА заголовков, query-параметров и верхнеуровневых
    ключей JSON-тела (имена санитизируются от переводов строк/управляющих символов). Значения (секреты, токены,
    тексты, id) не логируются никогда; URL с query-секретом не логируется."""
    try:
        hnames = [_sanitize_log_name(k, 60) for k in (headers.keys() if headers is not None else [])][:40]
    except Exception:
        hnames = []
    try:
        qs = (path or "").split("?", 1)[1] if "?" in (path or "") else ""
        qnames = [_sanitize_log_name(k, 60) for k in urllib.parse.parse_qs(qs, keep_blank_values=True).keys()][:20]
    except Exception:
        qnames = []
    if isinstance(body, dict):
        bkeys = [_sanitize_log_name(k, 60) for k in body.keys()][:40]
    elif raw_present and not json_ok:
        bkeys = ["<не JSON>"]
    elif raw_present and json_ok:
        bkeys = ["<не объект>"]
    else:
        bkeys = []
    return "заголовки: %s, query: %s, тело-ключи: %s" % (hnames, qnames, bkeys)

# ---- v156-fix11 (AUD-30): rate-limit POST /webhook (<= WEBHOOK_RATE_LIMIT за WEBHOOK_RATE_WINDOW с одного IP) ----
_RATE_LOCK = threading.Lock()
_RATE_HITS = {}

def webhook_rate_reset():
    """Сброс счётчиков rate-limit (тесты/диагностика)."""
    with _RATE_LOCK:
        _RATE_HITS.clear()

def _webhook_client_ip(handler):
    """IP клиента = TCP peer (client_address[0]). X-Forwarded-For НЕ доверяем: заголовок подделывается клиентом,
    иначе rate-limit обходится его сменой. На Render peer — прокси, значит bucket общий на прокси; при массовых
    легитимных вебхуках лимит поднимается env WEBHOOK_RATE_LIMIT (вопрос эксплуатации, см. отчёт)."""
    try:
        return str(handler.client_address[0])
    except Exception:
        return "?"

def webhook_rate_allow(ip, now=None):
    """Потокобезопасный rate-limit (Lock + deque на IP): True — запрос разрешён; False -> 429.
    WEBHOOK_RATE_LIMIT<=0 — выключен. Окно скользящее WEBHOOK_RATE_WINDOW секунд."""
    try:
        limit = int(WEBHOOK_RATE_LIMIT)
        win = max(1.0, float(WEBHOOK_RATE_WINDOW))
    except Exception:
        limit, win = 30, 60.0
    if limit <= 0:
        return True
    t = time.time() if now is None else float(now)
    key = str(ip or "?")
    with _RATE_LOCK:
        dq = _RATE_HITS.get(key)
        if dq is None:
            dq = collections.deque()
            _RATE_HITS[key] = dq
        while dq and (t - dq[0]) >= win:
            dq.popleft()
        if len(dq) >= limit:
            return False
        dq.append(t)
        if len(_RATE_HITS) > WEBHOOK_RATE_MAX_IPS:
            for k in list(_RATE_HITS.keys()):
                if k == key:
                    continue
                d = _RATE_HITS.get(k)
                while d and (t - d[0]) >= win:
                    d.popleft()
                if not d:
                    _RATE_HITS.pop(k, None)
                if len(_RATE_HITS) <= WEBHOOK_RATE_MAX_IPS // 2:
                    break
        return True

def _webhook_worker():
    while True:
        upd = WEBHOOK_Q.get()
        while not STATE_READY["v"]:
            time.sleep(0.2)   # состояние из Firebase ещё не загружено — не трогаем ST
        try:
            if MAX_RUNTIME.get("down"):
                # v156-fix11a2 (C4): MAX недоступен — входящие вебхуки не обрабатываем (без токена/MAX это бессмысленно
                # и может слать ответы в никуда); логируем с троттлингом и игнорируем до восстановления.
                WEBHOOK_STATS["ignored_max_down"] += 1
                nowt = time.time()
                if nowt - float(_WEBHOOK_DOWN_LOG.get("t") or 0) >= 60:
                    _WEBHOOK_DOWN_LOG["t"] = nowt
                    log("webhook: MAX недоступен — входящий апдейт проигнорирован (до восстановления MAX)")
                continue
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
    """HTTP-обработчик моста (AUD-30, fix11; v156-fix12 C1). ThreadingHTTPServer + socket timeout WEBHOOK_SOCK_TIMEOUT
    (10 с): медленный POST не блокирует /healthz. Порядок do_POST: путь -> пул слотов webhook (503 «busy» без чтения
    тела; троттлинг-лог) -> rate-limit (429) -> СЕКРЕТ (403, тело НЕ читаем) -> Content-Length (400/413) -> чтение
    тела (408 при таймауте, 400 при невалидном/коротком) -> JSON (400) -> enqueue (200 сразу; обработка в
    webhook-воркере). Внутренняя ошибка -> 500 (не 200). GET//healthz от пула слотов не зависят."""
    timeout = WEBHOOK_SOCK_TIMEOUT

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
        """AUD-30: /healthz (и / для Render health-check) -> 200 «taxi bridge ok»; любой другой путь -> 404.
        Rate-limit на GET не распространяется (health-check не должен получать 429)."""
        try:
            p = urllib.parse.urlsplit(self.path or "").path.rstrip("/") or "/"
            if p in ("/healthz", "/"):
                self._send(200, b"taxi bridge ok")
            else:
                self._send(404, b"not found")
        except Exception:
            try:
                self._send(500, b"internal error")
            except Exception:
                pass

    def _webhook_post_body(self):
        """C1 (fix12): обработка POST /webhook ПОСЛЕ захвата слота webhook: rate-limit -> секрет -> Content-Length ->
        чтение -> JSON -> enqueue -> 200. Исключения ловит do_POST (500; слот освобождается в finally)."""
        ip = _webhook_client_ip(self)
        if not webhook_rate_allow(ip):
            WEBHOOK_STATS["rate_limited"] += 1
            log(f"webhook 429: IP {ip} — превышен лимит {WEBHOOK_RATE_LIMIT} запросов/{WEBHOOK_RATE_WINDOW:g} с")
            self._send(429, b"too many requests")
            return
        # 1) СЕКРЕТ — ДО ТЕЛА: только заголовки X-Max-Bot-Api-Secret/X-Webhook-Secret и query ?secret=/?webhook_secret=.
        #    Невалидный/отсутствующий -> 403 сразу; тело не читается (body-secret больше не принимается).
        sec_ok, sec_srcs, sec_hit = webhook_secret_match(self.headers, self.path, None)
        if not sec_ok:
            WEBHOOK_STATS["bad_secret"] += 1
            if not WEBHOOK_SECRET:
                why = "WEBHOOK_SECRET не задан в env — /webhook отклоняет запросы"
            elif sec_srcs:
                why = "секрет не совпал (передан: " + ", ".join(sec_srcs) + ")"
            else:
                why = "секрет не передан (нет в заголовках/query)"
            log("webhook 403: " + why + "; " + webhook_diag(self.headers, self.path, None))
            self._send(403, b"forbidden")
            return
        # 2) Content-Length проверяем ДО чтения тела: невалидный/отрицательный -> 400, > 512 КБ -> 413
        cl_raw = self.headers.get("Content-Length")
        try:
            n = int(str(cl_raw).strip()) if cl_raw is not None else 0
        except Exception:
            log("webhook 400: невалидный Content-Length")
            self._send(400, b"bad length")
            return
        if n < 0:
            log("webhook 400: отрицательный Content-Length")
            self._send(400, b"bad length")
            return
        if n > WEBHOOK_MAX_BODY:
            WEBHOOK_STATS["too_large"] += 1
            log(f"webhook 413: Content-Length {n} > {WEBHOOK_MAX_BODY} — тело не читаю")
            self._send(413, b"payload too large")
            return
        raw = b""
        if n > 0:
            try:
                raw = self.rfile.read(n)
            except (socket.timeout, TimeoutError):
                WEBHOOK_STATS["timeouts"] += 1
                log(f"webhook 408: таймаут чтения тела (>{WEBHOOK_SOCK_TIMEOUT:g} с)")
                self._send(408, b"request timeout")
                return
            except Exception:
                log("webhook 400: ошибка чтения тела")
                self._send(400, b"bad body")
                return
            if len(raw) != n:
                log(f"webhook 400: тело короче Content-Length ({len(raw)} < {n})")
                self._send(400, b"bad body")
                return
        try:
            parsed = json.loads(raw.decode("utf-8")) if raw else None
        except Exception:
            parsed = None
            WEBHOOK_STATS["bad_json"] += 1
            self._send(400, b"bad json")
            return
        if not isinstance(parsed, dict):
            WEBHOOK_STATS["bad_json"] += 1
            self._send(400, b"bad update")
            return
        if sec_hit and sec_hit != ("заголовок " + WEBHOOK_SECRET_HEADERS[0]):
            # видно в логах, каким толерантным источником принят секрет (значение не логируется)
            log("webhook: секрет принят (источник: " + sec_hit + ")")
        webhook_enqueue(parsed)
        self._send(200, b"ok")

    def do_POST(self):
        """C1 (v156-fix12): путь -> неблокирующий захват слота webhook (нет слота -> 503 «busy» БЕЗ чтения тела,
        WEBHOOK_STATS["overloaded"], троттлинг-лог) -> rate-limit (429) -> СЕКРЕТ (403, тело НЕ читаем) ->
        Content-Length (400/413) -> чтение (408/400) -> JSON (400) -> enqueue -> 200. Внутренняя ошибка -> 500.
        Permit освобождается в finally (только если захвачен); /healthz и GET пул слотов не используют."""
        permit = None
        try:
            if not webhook_path_ok(self.path):
                self._send(404, b"not found")
                return
            WEBHOOK_STATS["received"] += 1
            permit = webhook_workers_acquire()
            if permit is None:
                WEBHOOK_STATS["overloaded"] = int(WEBHOOK_STATS.get("overloaded") or 0) + 1
                webhook_overload_log()
                self._send(503, b"busy")
                return
            try:
                self._webhook_post_body()
            finally:
                webhook_workers_release(permit)
                permit = None
        except Exception as e:
            WEBHOOK_STATS["internal"] += 1
            # не логируем текст исключения целиком (может содержать фрагменты запроса/секрет) — только тип
            log(f"webhook: сбой в do_POST: {type(e).__name__}")
            try:
                self._send(500, b"internal error")
            except Exception:
                pass
        finally:
            if permit is not None:   # подстраховка: слот освобождается при любом исходе
                webhook_workers_release(permit)

    def log_message(self, *a):
        pass

class BridgeHTTPServer(ThreadingHTTPServer):
    """v156-fix11 (AUD-30): многопоточный HTTP-сервер (каждый запрос — свой daemon-поток), сокет-таймаут на
    соединение задаётся в Health.timeout (10 с). Медленный POST не блокирует /healthz и другие запросы."""
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 64

def start_health():
    srv = BridgeHTTPServer(("0.0.0.0", PORT), Health)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    log(f"HTTP-сервер (ThreadingHTTPServer: health + POST /webhook) на порту {PORT}")
    return srv

# ---------------- Лог ----------------
def log(msg):
    print(time.strftime("%H:%M:%S"), msg, flush=True)

# ---------------- Главный цикл ----------------
def main():
    log("=== Мост MAX <-> Firebase запускается ===")
    try:
        _max_ssl_ctx()   # v156-fix11a2: проба CA-бандлов; одна строка «TLS: выбран бандл = …» (или DIAG+деградация)
    except Exception as e:
        log(f"TLS: не удалось выполнить пробу CA-бандлов MAX ({type(e).__name__}: {e})")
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
    # v156-fix11a2 (C4): TLS-провал/сеть MAX -> деградация, НЕ выход. Exit 1 — только HTTP 401 (неверный токен) и ошибка Firebase на старте.
    me, max_fatal = _max_startup_connect()
    if max_fatal:
        log("ОШИБКА: токен MAX не принят (HTTP 401). Проверь MAX_TOKEN")
        sys.exit(1)
    if me is not None:
        log(f"Бот: {me.get('first_name')} (id={me.get('user_id')}, ник {me.get('username')})")
    else:
        log(f"MAX: деградация — работаю без MAX (FCM/healthz/очередь/копии/заказы продолжают работать); "
            f"повторная проверка каждые {Q_MAX_RETRY_SEC} с")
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
        fcm_dead_housekeeping(now)   # v156-fix12 (C2): сводка fcmDead + чистка просроченных (>30 дн.) раз в час
        fcm_cleanup_housekeeping(now)   # v156-fix14 (B1, v9): housekeeping старых маркеров fcmCleanup (раз в час)
        track_cleanup_housekeeping(now)   # v156-fix13 (A3): часовая чистка taxi_rozh/track (AUD-38 остаток)
        if MAX_RUNTIME.get("down"):
            rr = max_recovery_tick(now)   # v156-fix11a2: повтор MAX раз в Q_MAX_RETRY_SEC; exit только при 401
            if rr == "fatal":
                log("ОШИБКА: токен MAX не принят (HTTP 401). Проверь MAX_TOKEN")
                sys.exit(1)
        elif MAX_MODE != "webhook":
            poll_updates()   # в webhook-режиме /updates не вызываем (MAX не даёт webhook + long polling вместе)
        time.sleep(1 + random.random())

if __name__ == "__main__":
    main()
