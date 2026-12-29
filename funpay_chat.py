"""Статусы заказов FunPay и сообщение с просьбой об отзыве."""
import json
import re
from enum import Enum
from types import SimpleNamespace as NS
import requests
from bs4 import BeautifulSoup

BASE = "https://funpay.com"

class enums:
    EventTypes = Enum("EventTypes", "NEW_MESSAGE NEW_ORDER ORDER_STATUS_CHANGED")
    OrderStatuses = Enum("OrderStatuses", "PAID CLOSED REFUNDED")

def _user_id(node):
    """ID пользователя из ссылки вида https://funpay.com/users/123/."""
    if node is None:
        return ""
    for el in [node, *node.select("[data-href], a[href]")]:
        found = re.search(r"/users/(\d+)", el.get("data-href") or el.get("href") or "")
        if found:
            return found[1]
    return ""

class Account:
    def __init__(self, golden_key, user_agent):
        self.http = requests.Session()
        self.http.headers["User-Agent"] = user_agent
        self.http.cookies.set("golden_key", golden_key, domain="funpay.com")
        self.chats = {}  # имя собеседника -> id чата

    def page(self, path):
        r = self.http.get(BASE + path, timeout=20)
        r.raise_for_status()
        soup = BeautifulSoup(r.text, "html.parser")
        body = soup.body
        if body is None:
            raise RuntimeError("FunPay вернул страницу без body")
        try:
            app = json.loads(body.get("data-app-data", "{}"))
        except (TypeError, ValueError) as exc:
            raise RuntimeError("Не удалось прочитать данные сессии FunPay") from exc
        if not app.get("userId") or not app.get("csrf-token"):
            raise RuntimeError("FunPay не признал golden_key или не выдал CSRF-токен")
        self.id, self.csrf = int(app["userId"]), app["csrf-token"]
        return soup

    def get(self):
        name = self.page("/").select_one(".user-link-name")
        self.username = name.text.strip() if name else str(self.id)
        return self

    def contacts(self):
        result = []
        for c in self.page("/chat/").select("a.contact-item"):
            name_node = c.select_one(".media-user-name")
            if not c.get("data-id") or name_node is None:
                continue
            try:
                chat_id = int(c["data-id"])
            except (TypeError, ValueError):
                continue
            name = name_node.get_text(" ", strip=True)
            self.chats[name] = chat_id
            result.append((chat_id, name, int(c.get("data-node-msg", 0) or 0)))
        return result

    def history(self, chat_id):
        r = self.http.get(BASE + "/chat/history", params={"node": chat_id, "last_message": 10**12},
                          headers={"x-requested-with": "XMLHttpRequest"}, timeout=20)
        r.raise_for_status()
        try:
            payload = r.json()
        except ValueError as exc:
            raise RuntimeError("FunPay вернул некорректную историю чата") from exc
        return (payload.get("chat") or {}).get("messages", [])

    def send_message(self, chat_id, text):
        request = {"action": "chat_message", "data": {"node": chat_id, "last_message": -1, "content": text}}
        r = self.http.post(BASE + "/runner/", timeout=20, headers={"x-requested-with": "XMLHttpRequest"},
                           data={"objects": "[]", "request": json.dumps(request), "csrf_token": self.csrf})
        r.raise_for_status()
        try:
            payload = r.json()
        except ValueError as exc:
            raise RuntimeError("FunPay вернул некорректный ответ при отправке сообщения") from exc
        response = payload.get("response") or {}
        error = response.get("error")
        if error:
            raise RuntimeError(f"FunPay не принял сообщение: {error}")
        if response.get("done") is False:
            raise RuntimeError("FunPay не подтвердил отправку сообщения")

    def get_chat_by_name(self, name, *_):
        if name not in self.chats:
            self.contacts()
        chat_id = self.chats.get(name)
        if chat_id is None:
            match = next((value for key, value in self.chats.items()
                          if key.casefold() == str(name).casefold()), None)
            chat_id = match
        if chat_id is None:
            raise KeyError(f"Чат с пользователем {name!r} не найден")
        return NS(id=chat_id)

    def orders(self):
        result = []
        for item in self.page("/orders/trade").select("a.tc-item"):
            order_node = item.select_one(".tc-order")
            buyer_node = item.select_one(".media-user-name")
            if order_node is None or buyer_node is None:
                continue
            classes = item.get("class", [])
            status = "REFUNDED" if "warning" in classes else "PAID" if "info" in classes else "CLOSED"
            price_text = getattr(item.select_one(".tc-price"), "text", "0")
            price_value = re.search(r"\d+(?:\.\d+)?", re.sub(r"\s", "", price_text).replace(",", "."))
            desc_node = item.select_one(".order-desc")
            result.append(NS(id=order_node.get_text(strip=True).lstrip("#"),
                             buyer_username=buyer_node.get_text(strip=True),
                             status=enums.OrderStatuses[status],
                             buyer_id=_user_id(buyer_node),
                             description=desc_node.get_text(" ", strip=True) if desc_node else "",
                             price=float(price_value[0]) if price_value else 0.0))
        return result

    def order_page(self, order_id):
        """Страница заказа: описание лота, покупатель, чат и статус.

        Разметка у FunPay неофициальная: чего не нашли, возвращаем пустым,
        и выдача кода по такому заказу будет остановлена.
        """
        soup = self.page(f"/orders/{order_id}/")
        marks = " ".join(x.get_text(" ", strip=True).lower() for x in soup.select("span.text-warning, span.text-success"))
        status = ("REFUNDED" if re.search(r"возврат|повернен|refund", marks)
                  else "CLOSED" if re.search(r"закрыт|закрит|closed", marks) else "PAID")
        title = description = ""
        params = {}
        for item in soup.select(".param-item"):
            head = item.select_one("h5")
            if head is None:
                continue
            name = head.get_text(" ", strip=True).lower()
            head.extract()
            for br in item.select("br"):
                br.replace_with("\n")
            text = item.get_text(" ", strip=True)
            params[name] = text
            if re.match(r"кратк|коротк|short", name):
                title = text
            elif re.match(r"подробн|докладн|детальн|detailed", name):
                description = text
        chat = soup.select_one(".chat[data-id]")
        chat_id = str(chat["data-id"]) if chat and str(chat["data-id"]).isdigit() else ""
        header = soup.select_one(".chat-header .media-user-name")
        return NS(id=order_id, params=params, title=title, description=description, chat_id=chat_id,
                  buyer_id=_user_id(header), status=enums.OrderStatuses[status])
