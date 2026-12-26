"""Статистика продаж аккаунта FunPay."""
import os, time
from collections import Counter
from datetime import datetime, timedelta
from FunPayAPI import Account, enums

def report():
    acc = Account(os.environ["GOLDEN_KEY"].strip(), user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/130 Safari/537.36").get()
    orders, cursor = [], None
    for _ in range(50):  # предел: 50 страниц истории
        result = acc.get_sells(start_from=cursor)
        cursor, page = result[0], result[1]
        orders += page
        if not cursor:
            break
        time.sleep(1)
    text = ["📊 Статистика продаж"]
    for title, days in (("За 24 часа", 1), ("За 7 дней", 7), ("За 30 дней", 30), ("Всё загруженное", None)):
        rows = [o for o in orders if days is None or o.date >= datetime.now() - timedelta(days=days)]
        done = [o for o in rows if o.status == enums.OrderStatuses.CLOSED]
        total = sum(o.price for o in done)
        waiting = sum(o.price for o in rows if o.status == enums.OrderStatuses.PAID)
        refunds = sum(o.status == enums.OrderStatuses.REFUNDED for o in rows)
        text.append(f"\n{title}\nПродажи: {len(done)} на {total:.2f}\n"
                    f"Средний чек: {total / len(done) if done else 0:.2f}\n"
                    f"Ждут подтверждения: {waiting:.2f}\nВозвраты: {refunds}")
    done = [o for o in orders if o.status == enums.OrderStatuses.CLOSED]
    text.append(f"\nПокупателей: {len({o.buyer_username for o in done})}")
    top = Counter(o.description[:60] for o in done).most_common(5)
    text.append("Топ товаров:\n" + "\n".join(f"{n} × {t}" for t, n in top))
    if cursor:
        text.append("\nИстория длинная: загружена не вся.")
    return "\n".join(text)[:4000]
