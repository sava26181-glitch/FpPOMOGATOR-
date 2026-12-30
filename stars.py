"""Автопродажа звёзд Telegram по заказам FunPay: покупка на Fragment с TON-кошелька.

Лот участвует, если в подробном описании есть метка #stars:100 (звёзд на единицу товара).
Кошелёк пополняется из Crypto Bot: Fragment принимает оплату только из TON-кошелька.
Платёж подписывается на сервере бота (библиотека fragment-api-lib), сид-фраза никуда не уходит.
Главное правило: если неизвестно, ушли деньги или нет, бот не платит повторно.
"""
import asyncio
import logging
import os
import re
import time
from datetime import datetime, timedelta, timezone

from aiogram.filters import Command, CommandObject
from aiogram.types import Message

import features
import orders
import store
import track

log = logging.getLogger("stars")
MARK = re.compile(r"(?i)#stars\s*:\s*(\d+)")
USERNAME = re.compile(r"^\s*(?:@|(?:https?://)?t\.me/)?([A-Za-z][A-Za-z0-9_]{4,31})/?\s*$")
COMMAND = re.compile(r"(?i)^\s*!(?:юз|user)\s+(\S+)\s*$")
MIN_STARS, MAX_STARS = 50, 10000  # больше только вручную
DAY_TON = 20.0
RETRY_AFTER = 600  # секунд после неясного платежа: подпись к этому времени точно истекла
NOT_SENT = ("INSUFFICIENT_BALANCE", "UNTRUSTED_PAYMENT", "ORDER_EXPIRED", "TRANSFER_FAILED")
FIELDS = ("order_id", "buyer_id", "chat_id", "username", "stars", "nano", "api_id", "state", "updated_at")
_lock = asyncio.Lock()  # платежи с одного кошелька только по очереди


class StarsError(Exception):
    """Деньги точно не списаны."""


class BadUser(StarsError):
    pass


class Unknown(Exception):
    """Неизвестно, ушёл ли платёж."""


def init():
    store.db("create table if not exists fp_stars (order_id text primary key, buyer_id text not null default '', "
             "chat_id text not null default '', username text not null default '', "
             "stars integer not null default 0, nano bigint not null default 0, "
             "api_id text not null default '', state text not null, updated_at double precision not null)")
    store.db("alter table fp_stars enable row level security")


def rows(where="1 = 1", args=()):
    return [dict(zip(FIELDS, r)) for r in
            store.db(f"select {', '.join(FIELDS)} from fp_stars where {where}", args)]


def get(order_id):
    found = rows("order_id = %s", (order_id,))
    return found[0] if found else None


def put(row, **changes):
    row.update(changes, updated_at=time.time())
    store.db(f"insert into fp_stars ({', '.join(FIELDS)}) values ({', '.join(['%s'] * len(FIELDS))}) "
             "on conflict (order_id) do update set "
             + ", ".join(f"{f} = excluded.{f}" for f in FIELDS[1:]), tuple(row[f] for f in FIELDS))


def enabled():
    return store.settings().get("stars") == "1"


def test_mode():
    return store.settings().get("stars_dry", "1") == "1"


def day_limit():
    return float(store.settings().get("stars_limit") or DAY_TON)


def spent_today():
    """TON за сегодня. Неясные платежи тоже считаются потраченными."""
    midnight = datetime.now(timezone(timedelta(hours=5))).replace(hour=0, minute=0, second=0, microsecond=0)
    return store.db("select coalesce(sum(nano), 0) from fp_stars where updated_at >= %s "
                    "and state in ('done', 'sending', 'unknown')", (midnight.timestamp(),))[0][0] / 1e9


def client():
    from fragment_api_lib.v3 import FragmentAPIv3
    seed = os.getenv("TON_SEED", "").strip()
    try:
        max_ton = float(os.getenv("STARS_MAX_TON", ""))
    except ValueError:
        max_ton = 0
    if not seed or max_ton <= 0:
        raise StarsError("не заданы TON_SEED и STARS_MAX_TON")
    return FragmentAPIv3(mnemonic=seed, wallet_type=os.getenv("STARS_WALLET_TYPE", "v5r1"),
                         fragment_cookies=os.getenv("FRAGMENT_COOKIES") or None,
                         trust={"max_ton_per_order": max_ton}, timeout=90)


def kyc():
    return bool(os.getenv("FRAGMENT_COOKIES"))


def cost(created):
    return sum(int(m["amount"]) for m in (created.get("payment") or {}).get("messages", []))


def quote(api, username, stars, key):
    """Счёт без оплаты: проверка получателя, суммы и адресов."""
    try:
        api.user_info(username)
    except Exception as e:
        if getattr(e, "status", None) in (400, 404):
            raise BadUser(f"Fragment не нашёл @{username}: {e}") from None
        raise StarsError(f"Fragment API недоступен: {e}") from None
    try:
        created = api.create_order("stars", username, stars, kyc=kyc(), idempotency_key=key)
        if created["order"]["status"] == "created":
            api.check_order(created)
    except Exception as e:
        raise StarsError(f"счёт не создан: {e}") from None
    return created


def buy(api, row):
    """Оплата одного заказа. Возвращается только после подтверждённой покупки."""
    created = quote(api, row["username"], row["stars"], f"fp:{row['order_id']}")
    order = created["order"]
    put(row, api_id=str(order["id"]))
    if order["status"] == "success":  # уже оплачен раньше с этим же ключом
        return
    if order["status"] != "created":
        raise Unknown(f"заказ на Fragment уже в статусе {order['status']}")
    nano = cost(created)
    if spent_today() + nano / 1e9 > day_limit():
        raise StarsError(f"дневной лимит {day_limit():g} TON (/stars limit), уже {spent_today():.2f}")
    try:
        prepared = api.prepare([created])
    except Exception as e:
        raise StarsError(f"платёж не подписан: {e}") from None
    put(row, state="sending", nano=nano)  # сначала база: перезапуск не оплатит второй раз
    try:
        result = api.submit(prepared, [created])
    except Exception as e:
        if getattr(e, "error_code", None) in NOT_SENT:
            raise StarsError(str(e)) from None
        raise Unknown(f"{getattr(e, 'error_code', type(e).__name__)}: {e}") from None
    if not result.get("success"):
        raise Unknown("API не подтвердил оплату")


def status_of(api, row):
    """Статус уже созданного заказа на Fragment или пустая строка."""
    if not row["api_id"]:
        return ""
    try:
        return api.get_order(row["api_id"])["order"]["status"]
    except Exception as e:
        log.warning("заказ %s: статус не получен (%s)", row["order_id"], type(e).__name__)
        return ""


def read_order(page):
    """(звёзды всего, юзернейм) из страницы заказа или None, если лот не про звёзды."""
    mark = MARK.search(f"{page.description}\n{page.title}")
    if not mark:
        return None
    count, username = 1, ""
    for name, value in page.params.items():
        if re.match(r"колич|quantity|amount", name):
            found = re.search(r"\d+", value)
            count = int(found[0]) if found else 1
        elif re.search(r"telegram|телеграм|username|юзернейм|юз", name):
            match = USERNAME.match(value)
            username = match[1] if match else ""
    return int(mark[1]) * count, username


def is_stars(acc, order_id):
    """Покупателю звёзд не нужно сообщение про коды Epic Games."""
    if not enabled():
        return False
    try:
        return read_order(acc.order_page(order_id)) is not None
    except Exception:
        log.warning("заказ %s: не понял, на звёзды ли", order_id)
        return False


async def tell(chat_id, text):
    if chat_id:
        try:
            await asyncio.to_thread(features.reply, chat_id, text)
        except Exception:
            log.warning("сообщение покупателю не отправлено")


async def owner(text):
    import funpay_helper
    await asyncio.to_thread(funpay_helper.notify, text)


async def problem(row, state, reason, buyer_text="Звёзды пока не отправлены. Продавец проверит и ответит здесь."):
    put(row, state=state)
    await tell(row["chat_id"], buyer_text)
    await asyncio.to_thread(track.mark, row["chat_id"], f"Заказ {row['order_id']}", reason)
    await owner(f"Звёзды по заказу #{row['order_id']}: {reason}")


async def done(row):
    put(row, state="done")
    await tell(row["chat_id"], f"{row['stars']} звёзд отправлены на @{row['username']}. "
                               "Проверьте и подтвердите, пожалуйста, заказ.")
    await owner(f"Заказ #{row['order_id']}: {row['stars']} зв. для @{row['username']}, "
                f"списано около {row['nano'] / 1e9:.3f} TON")


async def low_balance(api):
    try:
        threshold = float(os.getenv("STARS_LOW_TON", "5"))
        balance = int((await asyncio.to_thread(api.wallet_info))["balance_nano"]) / 1e9
    except Exception:
        return
    if balance < threshold:
        await owner(f"На кошельке {balance:.2f} TON. Пополните из Crypto Bot (Кошелёк → Вывести → TON):\n{api.address}")


async def deliver(acc, row):
    if not row["username"]:
        return await problem(row, "need_user", "нет юзернейма",
                             "Напишите ваш юзернейм Telegram так: !юз @username")
    if not MIN_STARS <= row["stars"] <= MAX_STARS:
        return await problem(row, "failed", f"{row['stars']} звёзд вне диапазона {MIN_STARS}-{MAX_STARS}")
    try:
        api = client()
        # живая проверка оплаты прямо перед списанием
        if (await asyncio.to_thread(acc.order_page, row["order_id"])).status.name != "PAID":
            return put(row, state="skip")
        if test_mode():
            created = await asyncio.to_thread(quote, api, row["username"], row["stars"], f"dry:{row['order_id']}")
            put(row, state="test")
            return await owner(f"ТЕСТ, не оплачено. Заказ #{row['order_id']}: {row['stars']} зв. для "
                               f"@{row['username']} стоили бы {cost(created) / 1e9:.3f} TON")
        await asyncio.to_thread(buy, api, row)
    except BadUser as e:
        return await problem(row, "need_user", str(e), "Не нашёл такой юзернейм. Напишите его так: !юз @username")
    except StarsError as e:
        return await problem(row, "failed", str(e))
    except Unknown as e:
        return await problem(row, "unknown", f"неизвестно, ушёл ли платёж ({e}). Повторно не плачу")
    except Exception as e:
        state = "unknown" if row["state"] == "sending" else "failed"
        return await problem(row, state, f"ошибка {type(e).__name__}")
    await done(row)
    await low_balance(api)


async def reconcile():
    """Неясные платежи: если Fragment подтвердил покупку, закрываем заказ. Ничего не тратит."""
    waiting = rows("state in ('sending', 'unknown')")
    if not waiting:
        return
    try:
        api = client()
    except Exception:
        return
    for row in waiting:
        if await asyncio.to_thread(status_of, api, row) == "success":
            await done(row)
        elif row["state"] == "sending":  # остался после перезапуска
            await problem(row, "unknown", "сервер перезапустился во время оплаты, проверьте кошелёк")


async def tick():
    """Новые оплаченные заказы с меткой #stars."""
    if not enabled():
        return
    async with _lock:
        await reconcile()
        acc = await asyncio.to_thread(features.account)
        since = float(store.settings().get("stars_since") or 0)
        for o in await asyncio.to_thread(orders.sync, acc, 30):
            if o["status"] != "paid" or o["paid_at"] < since:
                continue
            row = get(o["order_id"])
            if row is None:
                page = await asyncio.to_thread(acc.order_page, o["order_id"])
                found = read_order(page)
                row = dict.fromkeys(FIELDS, "")
                row.update(order_id=o["order_id"], buyer_id=str(page.buyer_id or o["buyer_id"]),
                           chat_id=str(o["chat_id"] or page.chat_id), stars=0, nano=0, state="skip")
                if found:
                    row.update(stars=found[0], username=found[1], state="new")
                elif not page.description:  # страница не разобралась: посмотрим ещё раз
                    continue
                put(row)
            if row["state"] == "new":
                await deliver(acc, row)


async def set_username(chat_id, author_id, text):
    """Команда покупателя !юз @name. True, если сообщение обработано."""
    match = COMMAND.match(str(text or ""))
    if not match or not enabled():
        return False
    name = USERNAME.match(match[1])
    async with _lock:
        waiting = [r for r in rows("state = 'need_user'") if r["buyer_id"] == str(author_id)]
        if not waiting:
            return False
        if not name:
            await tell(chat_id, "Это не похоже на юзернейм. Пример: !юз @username")
            return True
        row = waiting[0]
        put(row, username=name[1], state="new", chat_id=str(chat_id))
        await deliver(await asyncio.to_thread(features.account), row)
    return True


async def retry(order_id):
    """Повтор по команде владельца. Возвращает причину отказа или пустую строку."""
    async with _lock:
        row = get(order_id)
        if not row or row["state"] not in ("failed", "unknown", "need_user", "test"):
            return "Такого незавершённого заказа нет"
        if row["state"] == "unknown":
            if time.time() - row["updated_at"] < RETRY_AFTER:
                return "Платёж ещё может пройти. Повторите через 10 минут"
            status = await asyncio.to_thread(status_of, client(), row)
            if status == "success":
                await done(row)
                return ""
            if status != "created":
                return f"Статус на Fragment: {status or 'не получен'}. Проверьте кошелёк, повторять опасно"
        put(row, state="new")
        await deliver(await asyncio.to_thread(features.account), row)
    return ""


async def wallet_text():
    api = client()
    info = await asyncio.to_thread(api.wallet_info)
    return (f"Кошелёк: {api.address}\nБаланс: {int(info['balance_nano']) / 1e9:.3f} TON\n"
            f"Режим Fragment: {'свой аккаунт' if kyc() else 'через сервис'}\n"
            "Пополнение: Crypto Bot → Кошелёк → Вывести → TON → этот адрес")


def status_text():
    lines = [f"Автопродажа звёзд: {'вкл' if enabled() else 'выкл'} (/stars on|off)",
             f"Тестовый режим: {'вкл, деньги не тратятся' if test_mode() else 'выкл'} (/stars dry 1|0)",
             f"Сегодня: {spent_today():.2f} из {day_limit():g} TON (/stars limit 20)",
             "/stars wallet, /stars price юзернейм 100, /stars retry НОМЕР"]
    for r in rows("state in ('need_user', 'failed', 'unknown') order by updated_at desc limit 10"):
        lines.append(f"#{r['order_id']}: {r['state']}, @{r['username'] or '?'}, {r['stars']} зв.")
    return "\n".join(lines)


async def command(m: Message, command: CommandObject):
    args = (command.args or "").split()
    try:
        if args[:1] == ["on"]:
            if not enabled():  # старые заказы не трогаем
                store.set_setting("stars_since", str(time.time()))
            store.set_setting("stars", "1")
        elif args[:1] == ["off"]:
            store.set_setting("stars", "0")
        elif args[:1] == ["dry"] and args[1:] in (["0"], ["1"]):
            store.set_setting("stars_dry", args[1])
        elif args[:1] == ["limit"] and len(args) == 2:
            store.set_setting("stars_limit", str(float(args[1].replace(",", "."))))
        elif args[:1] == ["wallet"]:
            return await m.answer(await wallet_text(), parse_mode=None)
        elif args[:1] == ["price"] and len(args) == 3 and USERNAME.match(args[1]) and args[2].isdigit():
            name = USERNAME.match(args[1])[1]
            created = await asyncio.to_thread(quote, client(), name, int(args[2]), f"price:{name}:{time.time():.0f}")
            return await m.answer(f"{args[2]} зв.: {cost(created) / 1e9:.3f} TON (не оплачено)")
        elif args[:1] == ["retry"] and len(args) == 2:
            error = await retry(args[1].lstrip("#").upper())
            if error:
                return await m.answer(error)
        await m.answer(status_text(), parse_mode=None)
    except Exception as e:
        await m.answer(f"Не получилось: {e}"[:4000], parse_mode=None)


def setup(dp, mine):
    dp.message.register(command, Command("stars"), mine)
