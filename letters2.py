"""Безопасная интеграция с официальным LZT Market Letters 2 API."""
import json
import logging
import os
import re
import time
from html import unescape

import requests

log = logging.getLogger(__name__)
API_URL = "https://api.lzt.market/letters2"
CODE_RE = re.compile(r"(?<!\w)\d{6}(?!\w)")


class Letters2Error(RuntimeError):
    pass


def mailbox_registry():
    """MAILBOXES_JSON: {"1":{"email":"...","password":"..."}, ...}."""
    raw = os.getenv("MAILBOXES_JSON", "{}")
    try:
        value = json.loads(raw)
    except (TypeError, ValueError) as exc:
        raise Letters2Error("MAILBOXES_JSON содержит некорректный JSON") from exc
    if not isinstance(value, dict):
        raise Letters2Error("MAILBOXES_JSON должен быть JSON-объектом")
    result = {}
    for key, mailbox in value.items():
        ident = str(key).lstrip("#")
        if not ident.isdigit() or not isinstance(mailbox, dict):
            continue
        email, password = mailbox.get("email"), mailbox.get("password")
        if isinstance(email, str) and "@" in email and isinstance(password, str) and password:
            result[ident] = {"email": email.strip(), "password": password}
    return result


def mailbox_id_from_description(description):
    """Ищет явный маркер почты (#2, #mail:2 или mail_id=2)."""
    text = str(description or "")
    explicit = re.findall(r"(?i)(?:#mail\s*:\s*|mail_id\s*=\s*)(\d+)", text)
    if explicit:
        return explicit[-1] if len(set(explicit)) == 1 else None
    plain = re.findall(r"(?<![\w])#(\d+)(?!\w)", text)
    # При нескольких #N нельзя надёжно отличить ID почты от номера/метки лота.
    return plain[0] if len(plain) == 1 else None


def _timestamp(letter):
    # Поле date — поле даты, используемое API Letters 2; не считаем неизвестные даты свежими.
    try:
        stamp = float(letter.get("date"))
        if stamp > 10**12:
            stamp /= 1000
        return stamp
    except (TypeError, ValueError, AttributeError):
        return 0.0


def extract_epic_code(letters, since, max_age=900):
    if isinstance(letters, dict):
        letters = list(letters.values())
    if not isinstance(letters, list):
        return None
    now = time.time()
    for letter in sorted((x for x in letters if isinstance(x, dict)),
                         key=_timestamp, reverse=True):
        stamp = _timestamp(letter)
        if not stamp or stamp < since or now - stamp > max_age:
            continue
        content = " ".join(str(letter.get(k) or "") for k in
                           ("from", "sender", "email", "subject", "textPlain", "textHtml", "text"))
        normalized = unescape(re.sub(r"<[^>]+>", " ", content)).lower()
        if "epicgames" not in normalized and "epic games" not in normalized:
            continue
        # Не отправляем произвольный шестизначный номер: нужен контекст кода.
        if not re.search(r"(?i)(verification|security|login|код|подтвержден|verify)", normalized):
            continue
        match = CODE_RE.search(normalized)
        if match:
            return match.group(0)
    return None


def get_letters(mailbox, *, timeout=20, max_attempts=8, retry_delay=2):
    token = os.getenv("LZT_TOKEN", "").strip()
    if not token:
        raise Letters2Error("Не задан LZT_TOKEN")
    params = {"email": mailbox["email"], "password": mailbox["password"], "limit": 50}
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
    for attempt in range(max_attempts):
        try:
            response = requests.get(API_URL, params=params, headers=headers, timeout=timeout)
        except requests.RequestException as exc:
            if attempt + 1 == max_attempts:
                raise Letters2Error(f"Сетевая ошибка LZT ({type(exc).__name__})") from exc
            time.sleep(retry_delay * (attempt + 1))
            continue
        try:
            payload = response.json()
        except ValueError as exc:
            raise Letters2Error(f"LZT вернул не JSON (HTTP {response.status_code})") from exc
        errors = payload.get("errors", []) if isinstance(payload, dict) else []
        error_text = " ".join(map(str, errors)) if isinstance(errors, (list, tuple)) else str(errors)
        if "retry_request" in error_text.lower():
            if attempt + 1 == max_attempts:
                raise Letters2Error("LZT просит повторить запрос; исчерпан лимит повторов")
            time.sleep(retry_delay * (attempt + 1))
            continue
        if response.status_code in (401, 403):
            raise Letters2Error(f"Ошибка авторизации/доступа LZT (HTTP {response.status_code})")
        if response.status_code == 404:
            raise Letters2Error("Почта или письма не найдены в LZT")
        if not response.ok or errors:
            raise Letters2Error(f"Ошибка LZT (HTTP {response.status_code})")
        letters = payload.get("letters")
        if letters is None:
            raise Letters2Error("В ответе LZT отсутствует поле letters")
        return letters
    raise Letters2Error("Не удалось получить письма LZT")


def find_code(mailbox_id, *, since):
    registry = mailbox_registry()
    mailbox = registry.get(str(mailbox_id))
    if not mailbox:
        raise Letters2Error(f"Почтовый идентификатор #{mailbox_id} не настроен")
    letters = get_letters(mailbox)
    return extract_epic_code(letters, since)
