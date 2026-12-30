"""Автовыдача подарков Telegram за звёзды по заказам FunPay.

Лот участвует, если в его подробном описании есть метка #gift:15 (или #gift:15:мишка).
Звёзды списываются с аккаунта, подключённого через /tglogin. Главное правило: если
неизвестно, ушёл подарок или нет, бот его не повторяет, а зовёт владельца.
"""
import asyncio
import logging
import os
import re
import time
from datetime import datetime, timedelta, timezone

from aiogram.filters import Command, CommandObject
from aiogram.types import Message
from telethon import errors, functions, types

import features
import orders
import store
import tg_account
import track

log = logging.getLogger("gifts")
MARK = re.compile(r"(?i)#gift\s*:\s*(\d+)(?:\s*:\s*([^\s,;.]+))?")
USERNAME = re.compile(r"^\s*(?:@|(?:https?://)?t\.me/)?([A-Za-z][A-Za-z0-9_]{3,31})/?\s*$")
COMMAND = re.compile(r"(?i)^\s*!(?:юз|user)\s+(\S+)\s*$")
EMOJI = {"мишка": "🧸", "bear": "🧸", "сердце": "💝", "сердечко": "💝", "heart": "💝"}
MAX_COUNT = 10  # больше подарков на один заказ только вручную
DAY_LIMIT = 150
FIELDS = ("order_id", "buyer_id", "chat_id", "username", "stars", "emoji", "count", "sent",
          "state", "updated_at")
STOCK_EVERY = 300  # секунд между проверками остатка; после выдачи проверяем сразу
_lock = asyncio.Lock()
_stock_at = float("-inf")
_load_offer = _save_offer = None  # подключает funpay_lot_bot


class GiftError(Exception):
    """Подарок точно не отправлен."""


class BadUser(GiftError):
    pass


class Unknown(Exception):
    """Неизвестно, списались ли звёзды."""


def init():
    store.db("create table if not exists fp_gifts (order_id text primary key, buyer_id text not null default '', "
             "chat_id text not null default '', username text not null default '', "
             "stars integer not null default 0, emoji text not null default '', "
             "count integer not null default 1, sent integer not null default 0, "
             "state text not null, updated_at double precision not null)")
    store.db("alter table fp_gifts enable row level security")


def rows(where="1 = 1", args=()):
    return [dict(zip(FIELDS, r)) for r in
            store.db(f"select {', '.join(FIELDS)} from fp_gifts where {where}", args)]


def get(order_id):
    found = rows("order_id = %s", (order_id,))
    return found[0] if found else None


def put(row, **changes):
    row.update(changes, updated_at=time.time())
    store.db(f"insert into fp_gifts ({', '.join(FIELDS)}) values ({', '.join(['%s'] * len(FIELDS))}) "
             "on conflict (order_id) do update set "
             + ", ".join(f"{f} = excluded.{f}" for f in FIELDS[1:]), tuple(row[f] for f in FIELDS))


def enabled():
    return store.settings().get("gifts") == "1"


def day_limit():
    return int(store.settings().get("gifts_limit") or DAY_LIMIT)


def spent_today():
    midnight = datetime.now(timezone(timedelta(hours=5))).replace(hour=0, minute=0, second=0, microsecond=0)
    return store.db("select coalesce(sum(stars * sent), 0) from fp_gifts where updated_at >= %s",
                    (midnight.timestamp(),))[0][0]


def read_order(page):
    """(звёзды, эмодзи, количество, юзернейм) из страницы заказа или None, если лот не подарочный."""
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
    emoji = (mark[2] or "").lower()
    return int(mark[1]), EMOJI.get(emoji, emoji), count, username


def is_gift(acc, order_id):
    """Подарочному покупателю не нужно сообщение про коды Epic Games."""
    if not enabled():
        return False
    try:
        return read_order(acc.order_page(order_id)) is not None
    except Exception:
        log.warning("заказ %s: не понял, подарочный ли", order_id)
        return False


def pick(gifts, stars, emoji):
    """Обычный (не лимитированный) подарок ровно за эту цену."""
    fits = [g for g in gifts if isinstance(g, types.StarGift) and g.stars == stars
            and not (g.limited or g.sold_out or g.require_premium)]
    if emoji:
        fits = [g for g in fits if any(getattr(a, "alt", None) == emoji
                                       for a in getattr(g.sticker, "attributes", []))]
    if not fits:
        raise GiftError(f"нет подарка за {stars} звёзд {emoji}".strip())
    return fits[0]


async def send_gift(client, username, stars, emoji):
    """Один подарок. GiftError: точно не отправлен. Unknown: проверять вручную."""
    try:
        user = await client.get_entity(username)
    except (ValueError, errors.UsernameNotOccupiedError, errors.UsernameInvalidError):
        raise BadUser(f"пользователь @{username} не найден") from None
    if not isinstance(user, types.User) or user.bot:
        raise BadUser(f"@{username} не является аккаунтом пользователя")
    catalog = await client(functions.payments.GetStarGiftsRequest(hash=0))
    gift = pick(catalog.gifts, stars, emoji)
    invoice = types.InputInvoiceStarGift(peer=await client.get_input_entity(user), gift_id=gift.id)
    try:
        form = await client(functions.payments.GetPaymentFormRequest(invoice=invoice))
    except errors.RPCError as e:
        raise GiftError(f"Telegram отказал: {e}") from None
    price = sum(p.amount for p in form.invoice.prices)
    if form.invoice.currency != "XTR" or price != stars:
        raise GiftError(f"цена в Telegram {price} {form.invoice.currency}, а в лоте {stars} звёзд")
    try:
        await client(functions.payments.SendStarsFormRequest(form_id=form.form_id, invoice=invoice))
    except errors.RPCError as e:
        if (e.code or 500) >= 500:
            raise Unknown(str(e)) from None
        if "BALANCE_TOO_LOW" in str(e):
            raise GiftError("на аккаунте не хватает звёзд") from None
        raise GiftError(f"Telegram отказал: {e}") from None
    except Exception as e:
        raise Unknown(type(e).__name__) from None


async def tell(chat_id, text):
    if chat_id:
        try:
            await asyncio.to_thread(features.reply, chat_id, text)
        except Exception:
            log.warning("сообщение покупателю не отправлено")


async def owner(text):
    import funpay_helper
    await asyncio.to_thread(funpay_helper.notify, text)


async def problem(row, state, reason, buyer_text="Подарок не отправился. Продавец проверит и ответит здесь."):
    put(row, state=state)
    await tell(row["chat_id"], buyer_text)
    await asyncio.to_thread(track.mark, row["chat_id"], f"Заказ {row['order_id']}", reason)
    await owner(f"Подарок по заказу #{row['order_id']}: {reason}. Отправлено {row['sent']} из {row['count']}.")


def stock_lots():
    return [x for x in str(store.settings().get("gift_lots") or "").split(",") if x]


def lot_price(data):
    """Цена подарка в звёздах из метки #gift в описании или названии лота."""
    mark = MARK.search(f"{data.get('fields[desc][ru]', '')}\n{data.get('fields[summary][ru]', '')}")
    return int(mark[1]) if mark else 0


async def stars_balance():
    async with tg_account.lock:
        client = await tg_account.session_client()
        try:
            status = await client(functions.payments.GetStarsStatusRequest(peer=types.InputPeerSelf()))
        finally:
            await client.disconnect()
    return int(status.balance.amount)


async def add_lot(offer_id):
    data = await asyncio.to_thread(_load_offer, offer_id)
    if not lot_price(data):
        raise ValueError("в описании лота нет метки #gift:15")
    if "amount" not in data:
        raise ValueError("у лота нет поля «наличие»")
    store.set_setting("gift_lots", ",".join(dict.fromkeys(stock_lots() + [str(offer_id)])))


async def sync_stock():
    """Наличие в лотах = свободные звёзды // цена подарка. Ноль: лот выключается.

    Включает обратно только те лоты, которые выключил сам. Возвращает строки отчёта.
    """
    lots = stock_lots()
    if not lots:
        return []
    balance = await stars_balance()
    # оплаченные, но ещё не выданные заказы свои звёзды уже заняли
    reserved = sum(r["stars"] * (r["count"] - r["sent"]) for r in rows("state in ('new', 'need_user')"))
    # сверх дневного лимита не продаём: такие заказы всё равно не выдались бы
    free = max(0, min(balance - reserved, day_limit() - spent_today() - reserved))
    report = []
    for offer_id in lots:
        try:
            data = await asyncio.to_thread(_load_offer, offer_id)
            price = lot_price(data)
            if not price or "amount" not in data:
                report.append(f"Лот {offer_id}: нет метки #gift или поля «наличие», пропускаю")
                continue
            left, new = free // price, dict(data)
            flag, was = f"gift_off:{offer_id}", data.get("active") == "on"
            ours = store.settings().get(flag) == "1"
            if left:
                new["amount"] = str(left)
                if ours:
                    new["active"] = "on"
            else:
                new.pop("active", None)
            if new != data:
                await asyncio.to_thread(_save_offer, new)
            if not left and was:
                store.set_setting(flag, "1")
                await owner(f"Лот {offer_id} выключен: свободных звёзд {free}, нужно {price}")
            elif left and ours:
                store.set_setting(flag, "0")
                await owner(f"Лот {offer_id} снова включён, наличие {left}")
            state = "включён" if new.get("active") == "on" else "выключен"
            report.append(f"Лот {offer_id}: {left} заказов по {price} зв., {state}")
        except Exception as e:
            log.warning("лот %s: наличие не обновлено (%s: %s)", offer_id, type(e).__name__, e)
            report.append(f"Лот {offer_id}: не обновлён ({e})")
    return report


async def deliver(acc, row):
    order_id = row["order_id"]
    if not row["username"]:
        return await problem(row, "need_user", "нет юзернейма",
                             "Напишите ваш юзернейм Telegram так: !юз @username")
    if not 1 <= row["count"] <= MAX_COUNT:
        return await problem(row, "failed", f"в заказе {row['count']} подарков, отправьте вручную")
    async with tg_account.lock:
        try:
            client = await tg_account.session_client()
        except Exception as e:
            return await problem(row, "failed", f"аккаунт Telegram не подключён: {e}")
        try:
            while row["sent"] < row["count"]:
                if spent_today() + row["stars"] > day_limit():
                    return await problem(row, "failed", f"дневной лимит {day_limit()} звёзд (/gifts limit)")
                # живая проверка оплаты прямо перед списанием
                if (await asyncio.to_thread(acc.order_page, order_id)).status.name != "PAID":
                    return put(row, state="skip")
                put(row, state="sending")  # сначала запись в базу: перезапуск не отправит второй раз
                try:
                    await asyncio.wait_for(send_gift(client, row["username"], row["stars"], row["emoji"]), 90)
                except BadUser as e:
                    return await problem(row, "need_user", str(e),
                                         "Не нашёл такой юзернейм. Напишите его так: !юз @username")
                except GiftError as e:
                    return await problem(row, "failed", str(e))
                except (Unknown, asyncio.TimeoutError) as e:
                    return await problem(row, "unknown", f"неизвестно, ушёл ли подарок ({type(e).__name__}: {e}). "
                                         "Проверьте в Telegram до повтора")
                except Exception as e:  # ошибка до оплаты (связь, поиск пользователя)
                    return await problem(row, "failed", f"ошибка {type(e).__name__}")
                put(row, sent=row["sent"] + 1, state="new")
        finally:
            await client.disconnect()
    global _stock_at
    _stock_at = float("-inf")  # остаток изменился
    put(row, state="done")
    await tell(row["chat_id"], f"Подарок отправлен на @{row['username']}. "
                               "Проверьте и подтвердите, пожалуйста, заказ.")
    await owner(f"Подарок по заказу #{order_id} отправлен @{row['username']}: {row['count']} × {row['stars']} зв.")


async def tick():
    """Новые оплаченные заказы с меткой #gift. Вызывается раз в минуту и при новом заказе."""
    if not enabled():
        return
    async with _lock:
        for row in rows("state = 'sending'"):  # остались после перезапуска
            await problem(row, "unknown", "сервер перезапустился во время отправки, проверьте в Telegram")
        acc = await asyncio.to_thread(features.account)
        since = float(store.settings().get("gifts_since") or 0)
        for o in await asyncio.to_thread(orders.sync, acc, 30):
            if o["status"] != "paid" or o["paid_at"] < since:
                continue
            row = get(o["order_id"])
            if row is None:
                page = await asyncio.to_thread(acc.order_page, o["order_id"])
                found = read_order(page)
                row = dict.fromkeys(FIELDS, "")
                row.update(order_id=o["order_id"], buyer_id=str(page.buyer_id or o["buyer_id"]),
                           chat_id=str(o["chat_id"] or page.chat_id), stars=0, count=1, sent=0, state="skip")
                if found:
                    row.update(stars=found[0], emoji=found[1], count=found[2], username=found[3], state="new")
                elif not page.description:  # страница не разобралась: посмотрим ещё раз
                    continue
                put(row)
            if row["state"] == "new":
                await deliver(acc, row)
        global _stock_at
        if stock_lots() and time.monotonic() - _stock_at >= STOCK_EVERY:
            _stock_at = time.monotonic()
            await sync_stock()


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


async def status_text():
    lines = [f"Автовыдача подарков: {'вкл' if enabled() else 'выкл'} (/gifts on|off)",
             f"Сегодня: {spent_today()} из {day_limit()} звёзд (/gifts limit 300)",
             f"Лоты с авто-наличием: {', '.join(stock_lots()) or 'нет'} (/gifts lot ссылка, /gifts stock)"]
    for r in rows("state in ('need_user', 'failed', 'unknown') order by updated_at desc limit 10"):
        lines.append(f"#{r['order_id']}: {r['state']}, @{r['username'] or '?'}, {r['sent']}/{r['count']}")
    return "\n".join(lines)


async def check_account():
    """Проверка без траты звёзд: вход, баланс, доступные подарки."""
    async with tg_account.lock:
        client = await tg_account.session_client()
        try:
            status = await client(functions.payments.GetStarsStatusRequest(peer=types.InputPeerSelf()))
            catalog = await client(functions.payments.GetStarGiftsRequest(hash=0))
        finally:
            await client.disconnect()
    lines = [f"Звёзд на аккаунте: {status.balance.amount}", "Обычные подарки:"]
    for g in catalog.gifts:
        if isinstance(g, types.StarGift) and not (g.limited or g.sold_out or g.require_premium):
            emoji = next((a.alt for a in getattr(g.sticker, "attributes", []) if getattr(a, "alt", None)), "")
            lines.append(f"{emoji} {g.stars} зв.")
    return "\n".join(lines)


async def command(m: Message, command: CommandObject):
    args = (command.args or "").split()
    try:
        if args[:1] == ["on"]:
            if not enabled():  # старые заказы не трогаем
                store.set_setting("gifts_since", str(time.time()))
            store.set_setting("gifts", "1")
        elif args[:1] == ["off"]:
            store.set_setting("gifts", "0")
        elif args[:1] == ["limit"] and len(args) == 2 and args[1].isdigit():
            store.set_setting("gifts_limit", args[1])
        elif args[:1] == ["lot"] and len(args) == 2:
            found = re.search(r"(?:id=)?(\d+)$", args[1])
            if not found:
                return await m.answer("Пример: /gifts lot https://funpay.com/lots/offer?id=123")
            async with _lock:
                await add_lot(found[1])
                return await m.answer("\n".join(await sync_stock()))
        elif args[:1] == ["unlot"] and len(args) == 2:
            store.set_setting("gift_lots", ",".join(x for x in stock_lots() if x != args[1]))
        elif args[:1] == ["stock"]:
            async with _lock:
                return await m.answer("\n".join(await sync_stock()) or "Лотов нет: /gifts lot ссылка")
        elif args[:1] == ["test"]:
            return await m.answer((await check_account())[:4000], parse_mode=None)
        elif args[:1] == ["retry"] and len(args) == 2:
            async with _lock:
                row = get(args[1].lstrip("#").upper())
                if not row or row["state"] not in ("failed", "unknown", "need_user"):
                    return await m.answer("Такого незавершённого подарка нет, см. /gifts")
                put(row, state="new")
                await deliver(await asyncio.to_thread(features.account), row)
        await m.answer(await status_text(), parse_mode=None)
    except Exception as e:
        await m.answer(f"Не получилось: {e}"[:4000], parse_mode=None)


def setup(dp, mine):
    dp.message.register(command, Command("gifts"), mine)
