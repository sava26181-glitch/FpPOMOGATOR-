"""Заказы FunPay в базе: покупатель, лот, почта, статус и журнал выданных кодов.

Каждый заказ хранится отдельной строкой с ключом «номер заказа FunPay», поэтому
привязки переживают перезапуск сервера, а покупатель не может получить чужой код.
"""
import hashlib
import logging
import re
import threading
import time

import letters2
import store

log = logging.getLogger("orders")
# Строки из описания, которое создаёт автобай: в его названиях старое #7 — номер лота, не почты
AUTOBUY_MARKS = ("логин:пароль:почта:пароль почты", "login:password:email:email password")
REFRESH_LIMIT = 8  # сколько страниц заказов открываем за один проход
FIELDS = ("order_id", "buyer", "buyer_id", "chat_id", "title", "deal_id", "mailbox_key",
          "mailbox_hash", "note", "status", "price", "paid_at", "updated_at", "greeted",
          "review_asked", "sale_counted", "code_until")

# Автобай подключает сюда свои сделки: (название, описание) -> сделка или None
deal_matcher = lambda title, description: None
# и отдаёт почту купленного аккаунта: deal_id -> {"email", "password"} или None
deal_mailbox = lambda deal_id: None

_sync_lock = threading.Lock()
_last = [0.0, None]


def init():
    for table, cols in (
        ("fp_orders", "order_id text primary key, buyer text not null, buyer_id text not null default '', "
                      "chat_id text not null default '', title text not null default '', "
                      "deal_id text not null default '', mailbox_key text not null default '', "
                      "mailbox_hash text not null default '', note text not null default '', "
                      "status text not null, price double precision not null default 0, "
                      "paid_at double precision not null, updated_at double precision not null, "
                      "greeted integer not null default 0, review_asked integer not null default 0, "
                      "sale_counted integer not null default 0, code_until double precision not null default 0"),
        ("fp_codes", "mailbox_hash text not null, letter_key text not null, order_id text not null, "
                     "letter_date double precision not null, state text not null, "
                     "created_at double precision not null, primary key (mailbox_hash, letter_key)")):
        store.db(f"create table if not exists {table} ({cols})")
        store.db(f"alter table {table} enable row level security")


# ---------- база ----------
def _rows(where, args=()):
    return [dict(zip(FIELDS, row)) for row in
            store.db(f"select {', '.join(FIELDS)} from fp_orders where {where}", args)]


def get(order_id):
    rows = _rows("order_id = %s", (order_id,))
    return rows[0] if rows else None


def update(order_id, **changes):
    bad = set(changes) - set(FIELDS)
    if bad:
        raise ValueError(f"Неизвестные поля заказа: {bad}")
    changes["updated_at"] = time.time()
    store.db(f"update fp_orders set {', '.join(k + ' = %s' for k in changes)} where order_id = %s",
             (*changes.values(), order_id))


def claim_flag(order_id, flag):
    """Атомарно ставит отметку 0 -> 1. True получает только один вызов."""
    if flag not in ("greeted", "review_asked", "sale_counted"):
        raise ValueError(flag)
    return bool(store.db(f"update fp_orders set {flag} = 1 where order_id = %s and {flag} = 0 "
                         "returning order_id", (order_id,)))


def recent(limit=15):
    return _rows("1 = 1 order by paid_at desc limit %s", (limit,))


def of_buyer(author_id, chat_id):
    """Заказы автора сообщения, новые первыми.

    Главный признак — ID автора. Чат используется, только если ID покупателя неизвестен.
    """
    author, chat = str(author_id or ""), str(chat_id or "")
    result = []
    for o in _rows("(buyer_id = %s and buyer_id <> '') or (buyer_id = '' and chat_id = %s and chat_id <> '') "
                   "order by paid_at desc", (author, chat)):
        known = o["chat_id"]
        if o["buyer_id"] and known.isdigit() and chat.isdigit() and known != chat:
            continue  # покупатель пишет не в личный чат заказа (например, в общий чат)
        result.append(o)
    return result


def rivals(order):
    """Другие оплаченные заказы на том же ящике: чей код в письме, определить нельзя."""
    if not order["mailbox_hash"]:
        return []
    return _rows("mailbox_hash = %s and status = 'paid' and order_id <> %s",
                 (order["mailbox_hash"], order["order_id"]))


def pending_codes():
    return _rows("status = 'paid' and code_until > %s", (time.time(),))


# ---------- журнал кодов ----------
def letter_key(date, code):
    """Сам код в базе не хранится, только отпечаток письма."""
    return hashlib.sha256(f"{int(date)}:{code}".encode()).hexdigest()


def codes_sent(order_id):
    return store.db("select count(*) from fp_codes where order_id = %s and state = 'sent'", (order_id,))[0][0]


def last_sent_date(order_id):
    return store.db("select coalesce(max(letter_date), 0) from fp_codes "
                    "where order_id = %s and state = 'sent'", (order_id,))[0][0]


def claim_code(order, date, code):
    """Закрепляет письмо за заказом.

    'reserved' — письмо за этим заказом, но ещё не доставлено; 'sent' — уже выдано;
    'foreign' — принадлежит другому заказу.
    """
    key = letter_key(date, code)
    store.db("insert into fp_codes (mailbox_hash, letter_key, order_id, letter_date, state, created_at) "
             "values (%s, %s, %s, %s, 'reserved', %s) on conflict (mailbox_hash, letter_key) do nothing",
             (order["mailbox_hash"], key, order["order_id"], date, time.time()))
    owner, state = store.db("select order_id, state from fp_codes where mailbox_hash = %s and letter_key = %s",
                            (order["mailbox_hash"], key))[0]
    if owner != order["order_id"]:
        return "foreign"
    return "sent" if state == "sent" else "reserved"


def mark_code_sent(order, date, code):
    store.db("update fp_codes set state = 'sent' where mailbox_hash = %s and letter_key = %s and order_id = %s",
             (order["mailbox_hash"], letter_key(date, code), order["order_id"]))


# ---------- привязка почты ----------
def mailbox_of(key):
    """Почта по ключу заказа: 'deal:ID' — почта купленного аккаунта, '2' — почта #2."""
    if key.startswith("deal:"):
        box = deal_mailbox(key[5:])
        if not box:
            raise letters2.Letters2Fatal("В сделке автобая нет почты с паролем")
        return box
    return letters2.mailbox(key)


def resolve_mailbox(title, description, deal):
    """(ключ почты, причина отказа). Описание лота важнее названия; при сомнении — отказ."""
    ids = letters2.mailbox_ids(description)
    if len(ids) > 1:
        return "", "в описании лота несколько разных ID почты: " + ", ".join("#" + i for i in ids)
    if ids:
        return ids[0], ""
    if deal:  # метка в названии лота автобая — номер лота, а не ID почты
        return f"deal:{deal['id']}", ""
    if any(mark in description for mark in AUTOBUY_MARKS):
        return "", "лот создан автобаем, но его сделка не найдена"
    ids = letters2.mailbox_ids(title)
    if len(ids) == 1:
        return ids[0], ""
    return "", ("в названии лота несколько разных ID почты" if ids
                else "в описании лота нет ID почты (#1, #2, …)")


def bind(order_id, key):
    """Привязывает почту к заказу. Возвращает причину, если почта не готова к работе."""
    try:
        digest, note = letters2.mailbox_hash(mailbox_of(key)), ""
    except letters2.Letters2Error as exc:
        digest, note = "", str(exc)
    update(order_id, mailbox_key=key, mailbox_hash=digest, note=note)
    return note


def _enrich(acc, order):
    """Страница заказа: подробное описание, статус, покупатель, чат."""
    page = acc.order_page(order["order_id"])
    changes = {}
    # Страница может только снять отметку об оплате: «оплачен» подтверждает список продаж.
    if page.status.name != "PAID":
        changes["status"] = page.status.name.lower()
    if page.buyer_id and not order["buyer_id"]:
        changes["buyer_id"] = page.buyer_id
    if page.chat_id and not order["chat_id"]:
        changes["chat_id"] = page.chat_id
    update(order["order_id"], **changes)
    if not order["mailbox_key"]:
        title = page.title or order["title"]
        deal = deal_matcher(order["title"] + "\n" + title, page.description)
        key, note = resolve_mailbox(title + "\n" + order["title"], page.description, deal)
        if deal:
            update(order["order_id"], deal_id=str(deal["id"]))
        if key:
            bind(order["order_id"], key)
        else:
            update(order["order_id"], note=note)
    elif not order["mailbox_hash"]:
        bind(order["order_id"], order["mailbox_key"])  # почту могли добавить в настройки позже
    return page


def verify_paid(acc, order_id):
    """Живая проверка оплаты прямо перед выдачей. Возвращает свежую запись заказа."""
    order = get(order_id)
    page = _enrich(acc, order)
    if page.buyer_id and order["buyer_id"] and page.buyer_id != order["buyer_id"]:
        raise RuntimeError("Покупатель на странице заказа не совпадает с сохранённым")
    return get(order_id)


# ---------- синхронизация ----------
def sync(acc, max_age=0):
    """Сверяет список продаж с базой и возвращает текущие заказы (словари FIELDS)."""
    with _sync_lock:
        if _last[1] is not None and time.monotonic() - _last[0] < max_age:
            ids = _last[1]
        else:
            ids = _sync(acc)
            _last[:] = [time.monotonic(), ids]
        return _load(ids)


def _load(ids):
    if not ids:
        return []
    return _rows(f"order_id in ({', '.join(['%s'] * len(ids))})", tuple(ids))


def _sync(acc):
    listed = acc.orders()
    ids = [o.id for o in listed]
    known = {o["order_id"]: o for o in _load(ids)}
    # Самый первый запуск: старые заказы запоминаем, но покупателям о них не пишем.
    first_run = store.settings().get("orders_ready") != "1"
    now = time.time()
    for o in listed:
        status, old = o.status.name.lower(), known.get(o.id)
        if old is None:
            quiet = 1 if first_run or status != "paid" else 0
            store.db(
                "insert into fp_orders (order_id, buyer, buyer_id, chat_id, title, status, price, paid_at, "
                "updated_at, greeted, review_asked, sale_counted) "
                "values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) on conflict (order_id) do nothing",
                (o.id, o.buyer_username, o.buyer_id, "", o.description, status, o.price, now, now, quiet,
                 0 if status == "paid" else 1, 0 if status == "paid" else 1))
        elif old["status"] != status:
            update(o.id, status=status)
    if first_run:
        store.set_setting("orders_ready", "1")

    # Страницы открываем для оплаченных заказов без почты и для ушедших из списка.
    fresh = {o["order_id"]: o for o in _load(ids)}
    todo = [o for o in fresh.values() if o["status"] == "paid" and
            (not o["mailbox_hash"] or not o["buyer_id"]) and
            # с готовой причиной отказа повторяем не чаще раза в 10 минут
            (not o["note"] or now - o["updated_at"] > 600)]
    todo.sort(key=lambda o: -o["paid_at"])
    lost = [o for o in _rows("status = 'paid' order by updated_at limit 50") if o["order_id"] not in fresh
            and now - o["updated_at"] > 600]
    for o in (todo + lost)[:REFRESH_LIMIT]:
        try:
            _enrich(acc, o)
        except Exception as exc:
            log.warning("заказ %s: страница не прочитана (%s: %s)", o["order_id"], type(exc).__name__, exc)
    for o in _load(ids):
        if o["status"] == "paid" and not o["chat_id"]:
            try:
                update(o["order_id"], chat_id=str(acc.get_chat_by_name(o["buyer"]).id))
            except KeyError:
                log.warning("заказ %s: чат с покупателем не найден", o["order_id"])
    return ids
