"""Что требует вашего внимания: чаты без ответа и продажи за сегодня (для «Команд» iPhone)."""
import json
import logging
import re
import threading
import time
from datetime import datetime, timedelta, timezone

import orders
import store

log = logging.getLogger("track")
TZ = timezone(timedelta(hours=5))
# ответы бота, после которых покупатель ждёт именно вас
HANDOFF = re.compile(r"(?i)продавец (получил|проверит|ответит)|позвал продавца|передал вопрос продавцу")
_lock = threading.Lock()


def waiting():
    try:
        return json.loads(store.settings().get("waiting") or "{}")
    except ValueError:
        return {}


def mark(chat_id, name, text):
    """Чат ждёт ответа. Сбой базы не должен мешать отвечать покупателю."""
    try:
        with _lock:
            chats = waiting()
            chats[str(chat_id)] = {"name": str(name)[:60], "text": " ".join(str(text).split())[:120],
                                   "at": time.time()}
            newest = sorted(chats.items(), key=lambda x: x[1]["at"])[-30:]
            store.set_setting("waiting", json.dumps(dict(newest), ensure_ascii=False))
    except Exception:
        log.exception("чат %s не отмечен", chat_id)


def clear(chat_id):
    """Вы ответили сами: чат больше не ждёт."""
    try:
        with _lock:
            chats = waiting()
            if chats.pop(str(chat_id), None) is not None:
                store.set_setting("waiting", json.dumps(chats, ensure_ascii=False))
    except Exception:
        log.exception("отметка чата %s не снята", chat_id)


def report():
    """Короткий текст для уведомления на телефоне."""
    midnight = datetime.now(TZ).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    today = orders._rows("paid_at >= %s order by paid_at desc", (midnight,))
    sold = [o for o in today if o["status"] != "refunded"]
    lines = [f"Продажи сегодня: {len(sold)} на {sum(o['price'] for o in sold):g} ₽"]
    lines += [f"• {o['buyer']}: {o['price']:g} ₽" + (" (ждёт подтверждения)" if o["status"] == "paid" else "")
              for o in sold[:5]]
    chats = sorted(waiting().items(), key=lambda x: -x[1]["at"])
    lines.append(f"\nЖдут вашего ответа: {len(chats)}")
    for chat_id, c in chats[:8]:
        when = datetime.fromtimestamp(c["at"], TZ).strftime("%d.%m %H:%M")
        lines.append(f"• {c['name']} ({when}): {c['text']}\nhttps://funpay.com/chat/?node={chat_id}")
    return "\n".join(lines)
