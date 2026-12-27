"""Баланс и продажи аккаунта FunPay."""
import asyncio
from collections import Counter
from funpay import FunPayClient
from funpay_chat import Account
from funpay_helper import UA, golden_key

async def collect():
    async with FunPayClient(golden_key=golden_key()) as client:
        await client.initialize()
        balance = await client.finance.get_balance()
        page = await client.orders.get_sales()
        return balance, page.orders

def report():
    balance, orders = asyncio.run(collect())
    statuses = {o.id: o.status.name for o in Account(golden_key(), UA).get().orders()}
    text = [f"📊 Баланс для вывода: {balance.available_rub} ₽", f"Загружено последних заказов: {len(orders)}"]
    groups = {}
    for o in orders:
        status = statuses.get(str(o.id).lstrip("#"))
        groups.setdefault((status, str(getattr(o.currency, "value", o.currency))), []).append(o.price)
    names = {"CLOSED": "Продажи", "PAID": "Ждут подтверждения", "REFUNDED": "Возвраты"}
    for (status, currency), prices in groups.items():
        if status in names:
            text.append(f"{names[status]}: {len(prices)} на {sum(prices)} {currency}")
    top = Counter(o.description[:60] for o in orders).most_common(5)
    text.append("\nТоп товаров:\n" + "\n".join(f"{n} × {t}" for t, n in top))
    return "\n".join(text)[:4000]
