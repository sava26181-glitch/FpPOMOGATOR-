"""
Telegram-бот: создаёт лоты FunPay из сообщения.
Установка:  pip install aiogram requests beautifulsoup4
Переменные окружения: BOT_TOKEN, GOLDEN_KEY, OWNER_ID (ваш Telegram ID)
Запуск:     python funpay_lot_bot.py
"""
import asyncio, json, os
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

BASE = "https://funpay.com"
OWNER = int(os.environ["OWNER_ID"])

session = requests.Session()
session.headers["User-Agent"] = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/130 Safari/537.36"
session.cookies.set("golden_key", os.environ["GOLDEN_KEY"], domain="funpay.com")

# русское название строки -> поле формы FunPay
ALIASES = {
    "название": "fields[summary][ru]", "описание": "fields[desc][ru]",
    "название_en": "fields[summary][en]", "описание_en": "fields[desc][en]",
    "цена": "price", "количество": "amount", "сообщение": "fields[payment_msg][ru]",
}

def get_page(url):
    r = session.get(BASE + url, timeout=20)
    r.raise_for_status()
    return BeautifulSoup(r.text, "html.parser")

def load_form(node):
    """Возвращает (поля формы, варианты списков) и диагностирует ответ FunPay."""
    if not str(node).isdigit():
        raise ValueError("Номер раздела должен быть числом из URL раздела FunPay.")

    url = f"{BASE}/lots/offerEdit?node={int(node)}"
    response = session.get(url, timeout=20, allow_redirects=True)
    response.raise_for_status()
    page = BeautifulSoup(response.text, "html.parser")

    # Основной селектор FunPay; запасной поиск нужен, если сайт изменил CSS-класс формы.
    form = page.select_one("form.form-offer-editor")
    if form is None:
        candidates = page.select("form")
        for candidate in candidates:
            names = {el.get("name", "") for el in candidate.select("input[name], textarea[name], select[name]")}
            if "node_id" in names or any(name.startswith("fields[") for name in names):
                form = candidate
                break

    if form is None:
        title = page.title.get_text(" ", strip=True) if page.title else "без title"
        forms = page.select("form")
        form_info = [
            {"class": f.get("class", []), "inputs": [e.get("name") for e in f.select("input[name], textarea[name], select[name]")[:8]]}
            for f in forms[:4]
        ]
        final_url = response.url
        if "login" in final_url.lower() or "auth" in final_url.lower():
            reason = "FunPay перенаправил запрос на страницу входа. Cookie не принята сервером."
        elif response.status_code in (403, 429):
            reason = f"FunPay ограничил запрос (HTTP {response.status_code}); возможна защита от частых запросов."
        elif "captcha" in response.text.lower() or "cloudflare" in response.text.lower():
            reason = "Вместо формы FunPay вернул страницу проверки/защиты."
        else:
            reason = "Страница открылась, но ожидаемая форма редактирования не найдена. Возможно, изменился HTML FunPay или указан не ID категории."
        raise ValueError(
            f"Не удалось загрузить форму раздела {node}. {reason} "
            f"HTTP={response.status_code}; URL={final_url}; title={title}; найденные формы={form_info or 'нет'}. "
            "Проверьте, что число взято из URL /lots/ЧИСЛО/, а не из URL отдельного лота."
        )

    data, options = {}, {}
    for el in form.select("input[name], textarea[name], select[name]"):
        name = el["name"]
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

def create_lot(lot):
    node = lot["раздел"]
    home = get_page("/")
    header_csrf = json.loads(home.body["data-app-data"])["csrf-token"]
    data, _ = load_form(node)  # свежий csrf_token формы
    for key, value in lot.items():
        if key not in ("раздел", "товары"):
            data[ALIASES.get(key, key)] = value
    if lot.get("товары"):  # автовыдача: каждый товар с новой строки
        data["auto_delivery"] = "on"
        data["secrets"] = lot["товары"]
    data.update({"offer_id": "0", "node_id": node, "active": "on"})
    r = session.post(BASE + "/lots/offerSave", data=data, timeout=20, headers={
        "x-requested-with": "XMLHttpRequest", "x-csrf-token": header_csrf})
    r.raise_for_status()
    answer = r.json()
    if answer.get("error") or answer.get("errors"):
        raise ValueError(f"FunPay отклонил лот: {answer.get('errors') or answer.get('msg') or answer.get('error')}")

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
        parts = (m.text or "").split()
        if len(parts) != 2:
            return await m.answer("Укажите номер раздела из URL FunPay. Пример: /fields 248")
        node = parts[1]
        if not node.isdigit():
            return await m.answer("Номер раздела должен быть числом. Пример: /fields 248")
        data, options = await asyncio.to_thread(load_form, int(node))
    except Exception as e:
        return await m.answer(f"Ошибка: {e}\nПример: /fields 248")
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
    lot = pending.pop(c.message.message_id, None)
    await c.answer()
    await c.message.edit_reply_markup(reply_markup=None)
    if c.data != "ok" or lot is None:
        return await c.message.answer("Отменено.")
    try:
        await asyncio.to_thread(create_lot, lot)
        await c.message.answer("Запрос принят. Проверьте лот на FunPay.")
    except Exception as e:
        await c.message.answer(f"Не получилось: {e}")

async def main():
    init()
    bot = Bot(os.environ["BOT_TOKEN"])
    await webapp.start(load_form, create_lot)
    url = os.getenv("RENDER_EXTERNAL_URL")
    if url:
        await bot.set_chat_menu_button(chat_id=OWNER, menu_button=MenuButtonWebApp(
            text="Панель", web_app=WebAppInfo(url=url)))
    funpay_helper.start()
    auto = asyncio.create_task(autobuy.auto_loop(lambda t, **kw: bot.send_message(OWNER, t[:4000], **kw), create_lot))
    await dp.start_polling(bot)

if __name__ == "__main__":
    asyncio.run(main())
