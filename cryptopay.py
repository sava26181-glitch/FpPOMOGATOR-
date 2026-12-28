"""Оплата счёта Crypto Bot код-паролем из переменной CRYPTOBOT_PIN.

Защита: только разрешённый получатель, лимит на счёт и на день, одна попытка ввода.
После неясного результата автооплата блокируется до команды /pinreset.
"""
import asyncio
import json
import os
import re

import features
import store

AMOUNT = re.compile(r"Отправляете:\s*([\d.,]+)\s*USDT|You send:\s*([\d.,]+)\s*USDT", re.I)
PAYEE = re.compile(r"(?:Получатель|Recipient):\s*(.+)", re.I)
PAID = re.compile(r"оплачен|вы отправили|paid|you sent", re.I)


def pin():
    value = os.getenv("CRYPTOBOT_PIN", "").strip()
    return value if re.fullmatch(r"\d{4}", value) else ""


def check(text):
    """Сумма счёта, если его можно оплатить автоматически. Иначе ValueError с причиной."""
    amount, payee = AMOUNT.search(text or ""), PAYEE.search(text or "")
    if not amount or not payee:
        raise ValueError("не нашёл в счёте сумму или получателя")
    value = float((amount[1] or amount[2]).replace(",", "."))
    allowed = [p.strip().casefold() for p in os.getenv("CRYPTOBOT_PAYEES", "CrystalPAY").split(",")]
    if payee[1].strip().casefold() not in allowed:
        raise ValueError(f"получатель {payee[1].strip()} не в списке CRYPTOBOT_PAYEES")
    one = float(os.getenv("CRYPTOBOT_MAX_USDT", "10"))
    day = float(os.getenv("CRYPTOBOT_DAILY_USDT", "30"))
    if not 0 < value <= one:
        raise ValueError(f"сумма {value:g} USDT больше лимита на счёт {one:g}")
    if spent() + value > day:
        raise ValueError(f"дневной лимит {day:g} USDT, уже потрачено {spent():g}")
    return value


def spent():
    return float(store.settings().get("pin_spent:" + features.today(), 0))


def blocked():
    return store.settings().get("pin_blocked", "") == "1"


def reset():
    store.set_setting("pin_blocked", "")


async def enter_pin(url, code):
    """Открывает мини-приложение и набирает код на экранной клавиатуре. Ровно один раз."""
    from playwright.async_api import async_playwright
    async with async_playwright() as p:
        browser = await p.chromium.launch(args=["--no-sandbox", "--disable-dev-shm-usage"])
        try:
            page = await browser.new_page(viewport={"width": 390, "height": 844}, is_mobile=True, has_touch=True)
            await page.goto(url, timeout=45000)
            await type_pin(page, code)
            await page.wait_for_timeout(8000)
        finally:
            await browser.close()


async def type_pin(page, code):
    # Сначала убеждаемся, что это экран код-пароля со всеми цифрами, и только потом жмём
    await page.get_by_text(re.compile("код-пароль|passcode", re.I)).first.wait_for(timeout=30000)
    for digit in "0123456789":
        await page.get_by_text(digit, exact=True).last.wait_for(timeout=5000)
    for digit in code:
        await page.get_by_text(digit, exact=True).last.click()
        await page.wait_for_timeout(250)


async def pay(client, message, button_url):
    """message — сообщение Crypto Bot со счётом. Возвращает текст результата для владельца."""
    from telethon import functions
    if await asyncio.to_thread(blocked):
        raise ValueError("автооплата заблокирована после неясного результата. Проверьте Crypto Bot, затем /pinreset")
    value = await asyncio.to_thread(check, message.raw_text)
    bot = await client.get_input_entity("CryptoBot")
    view = await client(functions.messages.RequestWebViewRequest(
        peer=bot, bot=bot, platform="android", url=button_url))
    # До ввода кода: если сервер упадёт посередине, повторной попытки не будет
    day = "pin_spent:" + features.today()
    before = await asyncio.to_thread(spent)
    await asyncio.to_thread(store.set_setting, day, str(before + value))
    await asyncio.to_thread(store.set_setting, "pin_blocked", "1")
    try:
        await enter_pin(view.url, pin())
    except Exception as exc:
        # Текст ошибки не выводим: в нём может быть ссылка с данными входа
        raise ValueError(f"мини-приложение не отработало ({type(exc).__name__}). "
                         "Проверьте Crypto Bot, затем /pinreset") from None
    after = await client.get_messages("CryptoBot", ids=message.id)
    recent = await client.get_messages("CryptoBot", limit=3)
    number = re.search(r"#IV\w+", message.raw_text)
    proof = [m.raw_text for m in [after, *recent]
             if m and number and number[0] in m.raw_text and PAID.search(m.raw_text)
             and "Подтвердите" not in m.raw_text]
    if not proof:
        raise ValueError("код введён, но оплата не подтверждена. Проверьте Crypto Bot, затем /pinreset")
    await asyncio.to_thread(reset)
    return f"Оплачено {value:g} USDT.\n\n{proof[0]}"
