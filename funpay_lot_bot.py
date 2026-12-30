"""
Telegram-бот: создаёт лоты FunPay из сообщения.
Установка:  pip install aiogram requests beautifulsoup4
Переменные окружения: BOT_TOKEN, GOLDEN_KEY, OWNER_ID (ваш Telegram ID)
Запуск:     python funpay_lot_bot.py
"""
import asyncio, logging, os, re, time

REQUIRED = ("BOT_TOKEN", "OWNER_ID", "GOLDEN_KEY", "DATABASE_URL", "LZT_TOKEN")
if __name__ == "__main__":  # до остальных импортов: им эти переменные нужны сразу
    missing = [name for name in REQUIRED if not os.getenv(name)]
    if missing:
        raise SystemExit("Не заданы переменные окружения: " + ", ".join(missing))

import requests
import webapp
import stats
import autobuy
import store
from store import templates, save_template, delete_template, init
from aiogram.types import MenuButtonWebApp, WebAppInfo
from bs4 import BeautifulSoup
from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command
from aiogram.types import Message, CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup
import funpay_helper
from funpay_chat import Account
import orders
import withdraw
import gifts
import stars
from redact import setup_logging

BASE = "https://funpay.com"
OWNER = int(os.environ["OWNER_ID"])

# русское название строки -> поле формы FunPay
ALIASES = {
    "название": "fields[summary][ru]", "описание": "fields[desc][ru]",
    "название_en": "fields[summary][en]", "описание_en": "fields[desc][en]",
    "цена": "price", "количество": "amount", "сообщение": "fields[payment_msg][ru]",
}

def connect():
    """Новое подключение к FunPay: то же, через которое бот читает заказы и пишет в чат."""
    return Account(funpay_helper.golden_key(), funpay_helper.UA)

def get_page(url, acc=None):
    return (acc or connect()).page(url)

def page_reason(soup):
    """Что сам FunPay написал на странице вместо формы."""
    texts = []
    for node in soup.select("p.lead, .alert, .page-content h1, h1"):
        text = node.get_text(" ", strip=True)
        if text and text not in texts:
            texts.append(text)
    if not texts and soup.title:
        texts.append(soup.title.get_text(" ", strip=True))
    return " / ".join(texts)[:300]

def find_form(soup):
    return (soup.select_one("form.form-offer-editor") or soup.select_one("form[action*='offerSave']")
            or next((f for f in soup.select("form") if f.select_one("[name=node_id]")
                     and f.select_one("[name^='fields[']")), None))

def offer_form(acc, node):
    """Форма нового лота. Чтение можно безопасно повторить: лот при этом не создаётся."""
    node = str(node).strip()
    if not node.isdigit():
        raise ValueError(f"Неверный номер раздела FunPay: {node!r}. Нужны только цифры, например 248")
    path, reason = f"/lots/offerEdit?node={node}", ""
    for attempt in range(3):
        if attempt:
            time.sleep(2 * attempt)
        try:
            soup = acc.page(path)
            form = find_form(soup)
            if form is None:
                reason = page_reason(soup)
                # тот же адрес FunPay умеет отдавать и как JSON {"html": ...}
                r = acc.http.get(BASE + path, timeout=20, headers={"x-requested-with": "XMLHttpRequest"})
                try:
                    html = r.json().get("html") or ""
                except (ValueError, AttributeError):
                    html = r.text
                part = BeautifulSoup(html, "html.parser")
                form = find_form(part)
                reason = reason or page_reason(part)
            if form is not None:
                return form
        except requests.HTTPError as exc:
            code = exc.response.status_code
            if code == 404:
                raise ValueError(f"FunPay не нашёл раздел {node}. Проверьте номер раздела") from None
            reason = f"FunPay ответил HTTP {code}"
            if code < 500 and code != 429:
                break
        except requests.RequestException as exc:
            reason = f"нет связи с FunPay ({type(exc).__name__})"
    raise ValueError(f"FunPay не открыл форму лота для раздела {node}. "
                     f"Ответ FunPay: {reason or 'страница без пояснения'}")

def load_form(node, acc=None):
    """Возвращает (поля формы, варианты выпадающих списков)."""
    return form_fields(offer_form(acc or connect(), node))

def load_offer(offer_id, acc=None):
    """Поля уже существующего своего лота."""
    form = find_form((acc or connect()).page(f"/lots/offerEdit?offer={int(offer_id)}"))
    data = form_fields(form)[0] if form is not None else {}
    # чужой или удалённый лот: сохранение такой формы могло бы создать новый
    if str(data.get("offer_id")) != str(offer_id) or not data.get("node_id"):
        raise ValueError(f"FunPay не открыл лот {offer_id} для редактирования. Это точно ваш лот?")
    return data

def save_offer(data):
    acc = connect()
    fresh = load_offer(data["offer_id"], acc)  # свежая сессия и токен формы
    post_offer(acc, {**data, "csrf_token": fresh.get("csrf_token", "")},
               f"{BASE}/lots/offerEdit?offer={data['offer_id']}")

def form_fields(form):
    data, options = {}, {}
    for el in form.select("input[name], textarea[name], select[name]"):
        name = el["name"]
        if el.has_attr("disabled"):  # браузер такие поля не отправляет
            continue
        if el.name == "select":
            options[name] = [o["value"] for o in el.select("option") if o.get("value")]
            chosen = el.select_one("option[selected]")
            data[name] = chosen.get("value", "") if chosen else ""
        elif el.name == "textarea":
            data[name] = el.text
        elif el.get("type") == "checkbox":
            if el.has_attr("checked"):
                data[name] = "on"
        else:
            data[name] = el.get("value", "")
    return data, options

def parse(text):
    """Строки 'ключ: значение'. Всё после 'описание:' до следующего ключа идёт в описание."""
    result, key = {}, None
    for line in text.splitlines():
        head, sep, tail = line.partition(":")
        head = head.strip().lower()
        if sep and (head in ALIASES or head in ("раздел", "товары") or head.startswith("fields[")):
            key = head
            result[key] = tail.strip()
        elif key:
            result[key] += "\n" + line
    return {k: v.strip() for k, v in result.items()}

def find_offer(acc, node, title):
    """Есть ли среди своих лотов раздела такой: защита от дубля после обрыва связи."""
    clean = lambda x: re.sub(r"[\s\ufe0f]+", " ", x).strip()
    wanted = re.compile(re.escape(clean(title)) + r"(?!\d)")  # метка #7 не должна найти #70
    rows = acc.page(f"/lots/{node}/trade").select("a.tc-item, .tc-item")
    return any(wanted.search(clean(row.get_text(" "))) for row in rows)

def error_text(answer):
    """Ошибки формы: FunPay присылает их словарём или списком пар «поле, текст»."""
    errors = answer.get("errors") or []
    pairs = errors.items() if isinstance(errors, dict) else errors
    lines = [f"{p[0]}: {p[1]}" if isinstance(p, (list, tuple)) and len(p) == 2 else str(p) for p in pairs]
    return "; ".join(lines) or str(answer.get("msg") or answer.get("error"))

def save_answer(r):
    """Ответ offerSave. Причину отказа FunPay присылает и вместе с кодом 400, поэтому читаем тело."""
    try:
        answer = r.json()
    except ValueError:
        answer = None
    if isinstance(answer, dict) and (answer.get("error") or answer.get("errors")):
        raise ValueError(f"FunPay отклонил лот (HTTP {r.status_code}): {error_text(answer)}")
    if r.status_code >= 400 and r.status_code < 500:
        text = BeautifulSoup(r.text or "", "html.parser").get_text(" ", strip=True)[:300]
        raise ValueError(f"FunPay не принял лот: HTTP {r.status_code}. {text or 'без пояснения'}")
    r.raise_for_status()
    if not isinstance(answer, dict):
        raise requests.RequestException("ответ не JSON")
    return answer

def post_offer(acc, data, referer):
    """Отправляет форму лота на offerSave.

    Сначала в теле идёт CSRF-токен из формы. Если FunPay просит обновить страницу, пробуем
    токен сессии: такой отказ означает, что лот не сохранён, повтор безопасен.
    """
    tokens = list(dict.fromkeys(t for t in (data.get("csrf_token"), acc.csrf) if t))
    for attempt, token in enumerate(tokens, 1):
        r = acc.http.post(BASE + "/lots/offerSave", timeout=40,
                          data={**data, "csrf_token": token, "location": "trade"},
                          headers={"x-requested-with": "XMLHttpRequest", "x-csrf-token": acc.csrf,
                                   "referer": referer})
        try:
            return save_answer(r)
        except ValueError as exc:
            if "обновите страницу" not in str(exc).lower() or attempt == len(tokens):
                raise

def create_lot(lot):
    node, acc = str(lot["раздел"]).strip(), connect()
    data, _ = load_form(node, acc)  # свежий csrf_token формы
    for key, value in lot.items():
        if key not in ("раздел", "товары"):
            data[ALIASES.get(key, key)] = value
    if lot.get("товары"):  # автовыдача: каждый товар с новой строки
        data["auto_delivery"] = "on"
        data["secrets"] = lot["товары"]
    data.update({"offer_id": "0", "node_id": node, "active": "on"})
    problem = None
    try:  # создание не повторяем: иначе на FunPay появятся два одинаковых лота
        post_offer(acc, data, f"{BASE}/lots/offerEdit?node={node}")
    except requests.RequestException as exc:
        code = getattr(exc.response, "status_code", None)
        problem = f"HTTP {code}" if code else type(exc).__name__
    if problem:  # ответ не дошёл, но лот мог появиться
        try:
            if find_offer(acc, node, lot["название"]):
                return
        except Exception:
            logging.warning("не удалось проверить список лотов")
        raise ValueError(f"FunPay не подтвердил создание лота ({problem}). Проверьте свои лоты перед повтором")

def lot_exists(node, title):
    return find_offer(connect(), str(node).strip(), title)

dp = Dispatcher()
pending = {}
def keyboard(extra=()):
    rows = [[InlineKeyboardButton(text="📄 " + name, callback_data=f"t:{i}")]
            for i, name in enumerate(templates())]
    rows.append([InlineKeyboardButton(text="✅ Создать", callback_data="ok"),
                 InlineKeyboardButton(text="❌ Отмена", callback_data="no")])
    return InlineKeyboardMarkup(inline_keyboard=rows)

def show(lot):
    return "\n".join(f"{k}: {v}" for k, v in lot.items())[:4000]

@dp.message(Command("stats"))
async def show_stats(m: Message):
    await m.answer("Считаю, это может занять минуту…")
    try:
        await m.answer(await asyncio.to_thread(stats.report))
    except Exception as e:
        await m.answer(f"Не получилось: {e}")

@dp.message(Command("ai"))
async def test_ai(m: Message):
    try:
        await m.answer((await asyncio.to_thread(funpay_helper.check_ai))[:4000])
    except Exception as e:
        await m.answer(f"Не получилось: {e}")

@dp.message(Command("funpay"))
async def funpay_status(m: Message):
    await m.answer(await asyncio.to_thread(funpay_helper.diagnostics))

@dp.message(Command("prompt"))
async def set_prompt(m: Message):
    text = m.text.partition(" ")[2] if " " in m.text.split("\n")[0] else m.text.partition("\n")[2]
    text = text.strip()
    if not text:
        current = (await asyncio.to_thread(store.settings))["prompt"]
        return await m.answer(f"Сейчас: {current or 'пусто'}\n\nЗадать: /prompt ваш текст\nОчистить: /prompt -"[:4000])
    await asyncio.to_thread(store.set_setting, "prompt", "" if text == "-" else text)
    await m.answer("Сохранено")

autobuy.setup(dp, create_lot)
gifts.setup(dp, F.from_user.id == OWNER)
stars.setup(dp, F.from_user.id == OWNER)

@dp.message(Command("save"))
async def save(m: Message):
    head, _, body = m.text.partition("\n")
    name = head.partition(" ")[2].strip()[:40]
    if not name or not body.strip():
        return await m.answer("Формат:\n/save Название\nТекст описания")
    save_template(name, body.strip())
    await m.answer(f"Сохранено: {name}")

@dp.message(Command("templates"))
async def show_templates(m: Message):
    text = "\n\n".join(f"{n}:\n{t}" for n, t in templates().items())
    await m.answer(text[:4000] or "Пока пусто. Добавьте через /save")

@dp.message(Command("del"))
async def delete(m: Message):
    name = m.text.partition(" ")[2].strip()
    if name not in templates():
        return await m.answer("Не найдено. Пример: /del Название")
    delete_template(name)
    await m.answer("Удалено")

@dp.callback_query(F.data.startswith("t:"))
async def use_template(c: CallbackQuery):
    lot = pending.get(c.message.message_id)
    values = list(templates().values())
    i = int(c.data[2:])
    await c.answer()
    if lot is None or i >= len(values):
        return await c.message.answer("Отправьте данные лота ещё раз.")
    if lot.get("описание") != values[i]:
        lot["описание"] = values[i]
        await c.message.edit_text(show(lot), reply_markup=keyboard())
dp.message.filter(F.from_user.id == OWNER)
dp.callback_query.filter(F.from_user.id == OWNER)

@dp.message(Command("start", "help"))
async def start(m: Message):
    await m.answer(
        "1) /fields НОМЕР — поля раздела (номер из ссылки funpay.com/lots/НОМЕР/)\n"
        "2) Отправьте:\n\nраздел: 123\nназвание: Мой товар\nописание: Текст\nещё строка\n"
        "цена: 100\nколичество: 5\n\nДополнительно: товары:, сообщение:, fields[...]:\n\n"
        "Описания: /save Название (текст с новой строки), /templates, /del Название")

@dp.message(Command("fields"))
async def fields(m: Message):
    try:
        node = m.text.split()[1]
        data, options = await asyncio.to_thread(load_form, int(node))
    except Exception as e:
        return await m.answer(f"Ошибка: {e}\nПример: /fields 123")
    lines = [f"{n}: {' | '.join(options[n]) if n in options else ''}"
             for n in data if n.startswith("fields[")]
    if "server_id" in options:
        page = await asyncio.to_thread(get_page, f"/lots/offerEdit?node={int(node)}")
        lines.insert(0, "server_id: " + " | ".join(
            f"{o['value']} = {o.text.strip()}"
            for o in page.select("select[name=server_id] option") if o.get("value")))
    await m.answer(("\n".join(lines) or "Дополнительных полей нет")[:4000])

@dp.message(F.text)
async def preview(m: Message):
    lot = parse(m.text)
    missing = [k for k in ("раздел", "название", "цена") if not lot.get(k)]
    if missing or not lot["раздел"].isdigit():
        return await m.answer("Нужны строки: раздел (число), название, цена. См. /help")
    sent = await m.answer(show(lot), reply_markup=keyboard())
    pending[sent.message_id] = lot

@dp.callback_query()
async def confirm(c: CallbackQuery):
    await c.answer()
    if c.message is None:
        return
    lot = pending.pop(c.message.message_id, None)
    try:
        await c.message.edit_reply_markup(reply_markup=None)
    except Exception:  # кнопки уже убраны: на создание лота это не влияет
        logging.warning("не удалось убрать кнопки")
    if c.data != "ok" or lot is None:
        return await c.message.answer("Отменено.")
    try:
        await asyncio.to_thread(create_lot, lot)
        await c.message.answer("Запрос принят. Проверьте лот на FunPay.")
    except Exception as e:
        await c.message.answer(f"Не получилось: {e}")

async def main():
    setup_logging()
    init()
    orders.init()
    withdraw.init()
    gifts.init()
    stars.init()
    bot = Bot(os.environ["BOT_TOKEN"])
    # до запуска панели: покупку можно начать сразу после открытия Mini App
    autobuy._create_lot, autobuy._load_form, autobuy._lot_exists = create_lot, load_form, lot_exists
    autobuy._send = lambda t, **kw: bot.send_message(OWNER, t[:4000], **kw)
    autobuy._load_offer, autobuy._save_offer = load_offer, save_offer
    gifts._load_offer, gifts._save_offer = load_offer, save_offer
    await webapp.start(load_form, create_lot)
    url = os.getenv("RENDER_EXTERNAL_URL")
    if url:
        try:
            await bot.set_chat_menu_button(chat_id=OWNER, menu_button=MenuButtonWebApp(
                text="Панель", web_app=WebAppInfo(url=url)))
        except Exception:  # без кнопки бот всё равно должен работать
            logging.exception("Кнопка панели не установлена")
    funpay_helper.start()
    auto = asyncio.create_task(autobuy.auto_loop(lambda t, **kw: bot.send_message(OWNER, t[:4000], **kw), create_lot))
    await dp.start_polling(bot)

if __name__ == "__main__":
    asyncio.run(main())
