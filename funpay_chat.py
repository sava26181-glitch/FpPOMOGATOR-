"""Статусы заказов FunPay и сообщение с просьбой об отзыве."""
import json
from enum import Enum
from types import SimpleNamespace as NS
import requests
from bs4 import BeautifulSoup

BASE = "https://funpay.com"

class enums:
    EventTypes = Enum("EventTypes", "NEW_MESSAGE NEW_ORDER ORDER_STATUS_CHANGED")
    OrderStatuses = Enum("OrderStatuses", "PAID CLOSED REFUNDED")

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
        app = json.loads(soup.body.get("data-app-data", "{}"))
        if not app.get("userId"):
            raise RuntimeError("FunPay не признал golden_key")
        self.id, self.csrf = int(app["userId"]), app["csrf-token"]
        return soup

    def get(self):
        name = self.page("/").select_one(".user-link-name")
        self.username = name.text.strip() if name else str(self.id)
        return self

    def contacts(self):
        result = []
        for c in self.page("/chat/").select("a.contact-item"):
            chat_id, name = int(c["data-id"]), c.select_one(".media-user-name").text.strip()
            self.chats[name] = chat_id
            result.append((chat_id, name, int(c.get("data-node-msg", 0))))
        return result

    def history(self, chat_id):
        r = self.http.get(BASE + "/chat/history", params={"node": chat_id, "last_message": 10**12},
                          headers={"x-requested-with": "XMLHttpRequest"}, timeout=20)
        r.raise_for_status()
        return (r.json().get("chat") or {}).get("messages", [])

    def send_message(self, chat_id, text):
        request = {"action": "chat_message", "data": {"node": chat_id, "last_message": -1, "content": text}}
        r = self.http.post(BASE + "/runner/", timeout=20, headers={"x-requested-with": "XMLHttpRequest"},
                           data={"objects": "[]", "request": json.dumps(request), "csrf_token": self.csrf})
        r.raise_for_status()
        error = (r.json().get("response") or {}).get("error")
        if error:
            raise RuntimeError(f"FunPay не принял сообщение: {error}")

    def get_chat_by_name(self, name, *_):
        if name not in self.chats:
            self.contacts()
        return NS(id=self.chats[name])

    def orders(self):
        result = []
        for item in self.page("/orders/trade").select("a.tc-item"):
            classes = item.get("class", [])
            status = "REFUNDED" if "warning" in classes else "PAID" if "info" in classes else "CLOSED"
            result.append(NS(id=item.select_one(".tc-order").text.strip().lstrip("#"),
                             buyer_username=item.select_one(".media-user-name").text.strip(),
                             status=enums.OrderStatuses[status],
                             price=float("".join(c for c in getattr(item.select_one(".tc-price"), "text", "0")
                                                 if c.isdigit() or c == ".") or 0)))
        return result
