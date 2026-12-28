"""Вход в отдельный Telegram-аккаунт по номеру и оплата счетов Crypto Bot с подтверждением."""
import asyncio, os, re
from aiogram import F
from aiogram.filters import Command, CommandObject
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, Message, WebAppInfo
from telethon import TelegramClient, errors
from telethon.sessions import StringSession
import cryptopay
import store

login = {}    # незавершённый вход
pending = {}  # показанный, но не оплаченный счёт
lock = asyncio.Lock()
INVOICE = re.compile(r"^https://t\.me/(?:CryptoBot|send)\?start=(IV[\w-]+)$", re.I)


def make(session=""):
    return TelegramClient(StringSession(session), int(os.environ["TG_API_ID"]), os.environ["TG_API_HASH"])


async def web_step(step, body):
    """Шаги входа с веб-страницы. Код нельзя слать в чат: Telegram его аннулирует."""
    if step == "phone":
        if not (os.getenv("TG_API_ID") and os.getenv("TG_API_HASH")):
            raise RuntimeError("Не заданы TG_API_ID и TG_API_HASH")
        old = login.pop("client", None)
        if old:  # прошлая незавершённая попытка
            await old.disconnect()
        client = make()
        await client.connect()
        phone = body["value"].strip()
        sent = await client.send_code_request(phone)
        login.update(client=client, phone=phone, hash=sent.phone_code_hash)
        return "code"
    client = login.get("client")
    if client is None:  # сервер перезапустился посреди входа
        raise RuntimeError("Вход прерван, откройте окно заново и введите номер")
    if step == "code":
        try:
            await client.sign_in(login["phone"], body["value"].strip(), phone_code_hash=login["hash"])
        except errors.SessionPasswordNeededError:
            return "password"
    elif step == "password":
        await client.sign_in(password=body["value"])
    else:
        raise RuntimeError("Неизвестный шаг входа")
    await asyncio.to_thread(store.set_setting, "tg_session", client.session.save())
    await client.disconnect()
    login.clear()
    return "done"


async def session_client():
    session = (await asyncio.to_thread(store.settings)).get("tg_session")
    if not session:
        raise RuntimeError("Сначала войдите: /tglogin")
    client = make(session)
    await client.connect()
    if not await client.is_user_authorized():
        await client.disconnect()
        raise RuntimeError("Сессия не действует, войдите заново: /tglogin")
    return client


async def tglogin(m: Message):
    base = os.getenv("RENDER_EXTERNAL_URL")
    if not base:
        return await m.answer("Не задан RENDER_EXTERNAL_URL: страница входа недоступна")
    url = base.rstrip("/") + "/tg"
    await m.answer("Вход в аккаунт для Crypto Bot", reply_markup=InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="Войти по номеру", web_app=WebAppInfo(url=url))]]))


def web_button(message):
    """Адрес мини-приложения с кнопки оплаты или пустая строка."""
    for row in (message.buttons or []):
        for b in row:
            raw = getattr(b, "button", None)
            if "WebView" in type(raw).__name__:
                return raw.url
    return ""


async def pinreset(m: Message):
    await asyncio.to_thread(cryptopay.reset)
    await m.answer("Блокировка автооплаты снята")


async def pay(m: Message, command: CommandObject):
    found = INVOICE.match((command.args or "").strip())
    if not found:
        return await m.answer("Пример: /pay https://t.me/CryptoBot?start=IVxxxx")
    async with lock:
        try:
            client = await session_client()
            try:
                async with client.conversation("CryptoBot", timeout=30) as conv:
                    await conv.send_message(f"/start {found[1]}")
                    reply = await conv.get_response()
                url = web_button(reply)
                if url and cryptopay.pin():
                    await m.answer("Плачу счёт…")
                    try:
                        return await m.answer((await cryptopay.pay(client, reply, url))[:4000], parse_mode=None)
                    except ValueError as e:
                        return await m.answer(f"Не оплатил: {e}\n\n{reply.raw_text}"[:4000], parse_mode=None)
            finally:
                await client.disconnect()
        except Exception as e:
            return await m.answer(f"Не открыл счёт: {type(e).__name__}. Проверьте Crypto Bot."[:4000])
        buttons = [b.text for row in (reply.buttons or []) for b in row]
        pending.clear()
        pending.update(id=reply.id, buttons=buttons)
        # Без CRYPTOBOT_PIN код-пароль вводит владелец
        if url:
            pending.clear()
            return await m.answer(f"{reply.raw_text}\n\nОплату подтверждает код-пароль Crypto Bot. "
                                  "Добавьте CRYPTOBOT_PIN или подтвердите сами."[:4000], parse_mode=None,
                                  reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(
                                      text="Открыть счёт", url=f"https://t.me/CryptoBot?start={found[1]}")]]))
    await m.answer((reply.raw_text + "\n\nКнопки:\n" + "\n".join(f"{i}: {t}" for i, t in enumerate(buttons))
                    + "\n\nПроверьте сумму. Нажать кнопку: /press номер")[:4000], parse_mode=None)


async def press(m: Message, command: CommandObject):
    arg = (command.args or "").strip()
    async with lock:
        if not arg.isdigit() or not pending or int(arg) >= len(pending["buttons"]):
            return await m.answer("Нет такой кнопки. Откройте счёт: /pay ссылка")
        msg_id = pending["id"]
        pending.clear()  # одно нажатие на один показ: повторной оплаты не будет
        try:
            client = await session_client()
            try:
                msg = await client.get_messages("CryptoBot", ids=msg_id)
                await msg.click(int(arg))
                await asyncio.sleep(4)
                last = (await client.get_messages("CryptoBot", limit=1))[0]
                after = await client.get_messages("CryptoBot", ids=msg_id)
            finally:
                await client.disconnect()
        except Exception as e:
            return await m.answer(f"Результат неизвестен: {e}. Проверьте Crypto Bot вручную до повтора."[:4000])
    buttons = [b.text for row in (after.buttons or []) for b in row] if after else []
    if buttons:
        pending.update(id=msg_id, buttons=buttons)
    text = after.raw_text if after else ""
    await m.answer(f"Счёт сейчас:\n{text}\nКнопки: {list(enumerate(buttons))}\n\n"
                   f"Последнее сообщение:\n{last.raw_text}"[:4000], parse_mode=None)


async def tgout(m: Message):
    try:
        client = await session_client()
        await client.log_out()
    except Exception as e:
        await m.answer(f"{e}. Проверьте Настройки → Устройства в Telegram.")
    await asyncio.to_thread(store.set_setting, "tg_session", "")
    await m.answer("Сессия удалена из бота")


def setup(dp, mine):
    for handler, name in ((tglogin, "tglogin"), (pay, "pay"), (press, "press"), (tgout, "tgout"), (pinreset, "pinreset")):
        dp.message.register(handler, Command(name), mine, F.chat.type == "private")
