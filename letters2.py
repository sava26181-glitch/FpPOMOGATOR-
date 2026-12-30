"""Безопасная интеграция с официальным LZT Market Letters 2 API.

Документация: https://lzt-market.readme.io/reference/managinggetletters2
Ответ 200: {"email", "letters": [{"from", "date", "textPlain", "textHtml"}], "system_info"}.
Лимит /letters и /letters2 общий: 5 запросов в минуту (меняется через LETTERS_PER_MINUTE,
после HTTP 429 бот возвращается к 5). Повторы после retry_request в нём не считаются,
пока LZT не ответил 429.
"""
import hashlib
import json
import logging
import os
import re
import threading
import time
from collections import deque
from html import unescape

import requests

log = logging.getLogger(__name__)
API_URL = "https://api.lzt.market/letters2"
# границы только по латинице: в японском и китайском код стоит вплотную к буквам
CODE_RE = re.compile(r"(?<![A-Za-z0-9_#&.,/=-])\d{6}(?![A-Za-z0-9_/=-])")
# слова о подтверждении на всех языках писем Epic
CONTEXT_RE = re.compile(
    r"(?i)(verif|security|login|log in|sign in|one[- ]time|code|codice|c[oó]digo|\bkod|do[gğ]rula|güvenlik|"
    r"seguridad|seguran[çc]a|sicurezza|код|подтвержд|безопасност|вход|"
    r"コード|認証|认证|验证|驗證|代码|代碼|코드|인증|رمز|รหัส)")
RETRY_REQUEST_MAX = 100  # столько повторов разрешает документация


class Letters2Error(RuntimeError):
    """fatal=True: повторять бессмысленно, нужно вмешательство продавца."""
    fatal = False


class Letters2Fatal(Letters2Error):
    fatal = True


# ---------- лимит запросов ----------
class RateLimiter:
    """Скользящее окно, общее для всех чатов и проверки купленных аккаунтов."""

    def __init__(self, calls=5, period=60.0):
        self.calls, self.period = calls, period
        self.used, self.blocked_until = deque(), 0.0
        self.strict = False  # LZT уже отвечал 429: считаем каждый запрос
        self.lock = threading.Lock()

    def acquire(self, deadline):
        while True:
            with self.lock:
                now = time.monotonic()
                while self.used and now - self.used[0] >= self.period:
                    self.used.popleft()
                wait = max(0.0, self.blocked_until - now)
                if not wait and len(self.used) < self.calls:
                    self.used.append(now)
                    return
                if not wait:
                    wait = self.period - (now - self.used[0])
            if now + wait > deadline:
                raise Letters2Error("Очередь к Letters 2 занята (лимит запросов LZT в минуту)")
            time.sleep(min(wait + 0.05, 5))

    def block(self, seconds):
        with self.lock:
            self.blocked_until = max(self.blocked_until, time.monotonic() + seconds)

    def slow_down(self):
        with self.lock:
            self.calls, self.strict = min(self.calls, 5), True


def _per_minute():
    try:
        return max(1, int(os.getenv("LETTERS_PER_MINUTE", "5")))
    except ValueError:
        return 5


limiter = RateLimiter(calls=_per_minute())


# ---------- почты ----------
def _valid(email, password):
    return isinstance(email, str) and "@" in email and isinstance(password, str) and bool(password)


def mailbox_registry():
    """MAILBOXES_JSON: {"1":{"email":"...","password":"..."}, ...}
    и/или пары MAILBOX_1_EMAIL + MAILBOX_1_PASSWORD. Количество почт не ограничено."""
    raw = os.getenv("MAILBOXES_JSON", "").strip() or "{}"
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        # from None: текст исходной ошибки может содержать кусок JSON с паролем
        raise Letters2Fatal("MAILBOXES_JSON содержит некорректный JSON") from None
    if not isinstance(value, dict):
        raise Letters2Fatal("MAILBOXES_JSON должен быть JSON-объектом")
    result = {}
    for key, mailbox in value.items():
        ident = str(key).strip().lstrip("#")
        if not ident.isdigit() or not isinstance(mailbox, dict):
            continue
        email, password = mailbox.get("email"), mailbox.get("password")
        if _valid(email, password):
            result[str(int(ident))] = {"email": email.strip(), "password": password}
    for key, email in os.environ.items():
        match = re.fullmatch(r"MAILBOX_(\d+)_EMAIL", key)
        password = os.getenv(f"MAILBOX_{match[1]}_PASSWORD") if match else None
        if match and _valid(email, password):
            result[str(int(match[1]))] = {"email": email.strip(), "password": password}
    return result


def mailbox_ids(description):
    """Все разные ID почты в тексте. Явные #mail:2 / mail_id=2 важнее простого #2."""
    text = str(description or "")
    found = re.findall(r"(?i)(?:#mail\s*:\s*|mail_id\s*=\s*)(\d+)", text)
    if not found:
        found = re.findall(r"(?<![\w&])#(\d+)(?!\w)", text)
    return list(dict.fromkeys(str(int(x)) for x in found))


def mailbox_id_from_description(description):
    """ID почты или None, если его нет либо указано несколько разных."""
    ids = mailbox_ids(description)
    return ids[0] if len(ids) == 1 else None


def mailbox_from_secret(secret):
    """Почта и пароль из строки «логинEpic:пароль:почта:парольПочты» или None."""
    line = next((x for x in str(secret or "").splitlines() if x.strip()), "").strip()
    found = list(re.finditer(r"(?:^|:)([^\s:@]+@[^\s:@]+\.[^\s:@]+):", line))
    if not found:
        return None
    match = found[-1]
    # одна почта в самом начале — это логин Epic, а не почтовый ящик
    if match.start() == 0 and match.group(0)[0] != ":":
        return None
    password = line[match.end():].strip()
    return {"email": match[1], "password": password} if password not in ("", "—") else None


def mailbox_hash(mailbox):
    """Необратимый ключ ящика для базы: сам адрес не сохраняем."""
    return hashlib.sha256(mailbox["email"].strip().lower().encode()).hexdigest()[:32]


# ---------- разбор писем ----------
def _timestamp(letter):
    # date — целое число по документации; письму без даты не верим.
    try:
        stamp = float(letter.get("date"))
        if stamp > 10**12:
            stamp /= 1000
        return stamp
    except (TypeError, ValueError, AttributeError):
        return 0.0


def _plain(html):
    text = re.sub(r"(?is)<!--.*?-->|<(style|head|script)\b[^>]*>.*?</\1\s*>", " ", str(html or ""))
    return unescape(re.sub(r"(?s)<[^>]+>", " ", text))


def _from_epic(letter):
    sender = str(letter.get("from") or letter.get("sender") or "").lower()
    addresses = re.findall(r"[\w.+-]+@([\w.-]+)", sender)
    if addresses:  # реальный адрес важнее отображаемого имени
        host = addresses[-1].rstrip(".")
        return host == "epicgames.com" or host.endswith(".epicgames.com")
    return sender.strip(" \"'<>") in ("epic games", "epicgames", "epicgames.com")


def _code_in(text):
    """Единственный код рядом со словом о подтверждении. При сомнении — None."""
    text = re.sub(r"\s+", " ", text)
    near = [m[0] for m in CODE_RE.finditer(text)
            if CONTEXT_RE.search(text[max(0, m.start() - 200):m.end() + 60])]
    codes = list(dict.fromkeys(near))
    return codes[0] if len(codes) == 1 else None


def _standalone(html, text):
    """Шесть цифр отдельным блоком письма: так Epic показывает код на любом языке."""
    html = unescape(re.sub(r"(?is)<!--.*?-->|<(style|head|script)\b[^>]*>.*?</\1\s*>", " ", str(html or "")))
    found = re.findall(r">\s*(\d{6})\s*<", html) + re.findall(r"(?m)^\s*(\d{6})\s*$", text)
    codes = list(dict.fromkeys(found))
    return codes[0] if len(codes) == 1 else None


def _letter_code(letter):
    subject = str(letter.get("subject") or "")
    text = str(letter.get("textPlain") or letter.get("text") or "")
    html = letter.get("textHtml")
    plain = _plain(html)
    code = _standalone(html, text) if CONTEXT_RE.search(f"{subject} {text} {plain}") else None
    return code or _code_in(f"{subject} {text}") or _code_in(f"{subject} {plain}")


def extract_codes(letters, since, max_age=900):
    """[(дата, код)] из свежих писем Epic, новые первыми."""
    if isinstance(letters, dict):
        letters = list(letters.values())
    if not isinstance(letters, list):
        return []
    now, result = time.time(), []
    for letter in letters:
        if not isinstance(letter, dict):
            continue
        stamp = _timestamp(letter)
        if not stamp or stamp < since or now - stamp > max_age or stamp > now + 300:
            continue
        if not _from_epic(letter):
            continue
        code = _letter_code(letter)
        if code:
            result.append((stamp, code))
    return sorted(result, reverse=True)


def extract_epic_code(letters, since, max_age=900):
    codes = extract_codes(letters, since, max_age)
    return codes[0][1] if codes else None


def describe(letters, since=0, max_age=900):
    """Сводка для продавца, почему нет кода. Без адресов, паролей и самих кодов."""
    if isinstance(letters, dict):
        letters = list(letters.values())
    letters = [x for x in letters or [] if isinstance(x, dict)]
    epic = [x for x in letters if _from_epic(x)]
    now = time.time()
    text = f"писем получено: {len(letters)}, от Epic: {len(epic)}"
    undated = sum(1 for x in letters if not _timestamp(x))
    if undated:
        text += f", без даты: {undated}"
    newest = max((_timestamp(x) for x in epic), default=0)
    if newest:
        text += f", последнее от Epic {int(max(0, now - newest) // 60)} мин назад"
    fresh = [x for x in epic if _timestamp(x) >= since and now - _timestamp(x) <= max_age]
    codes = extract_codes(letters, since, max_age)
    text += f", свежих писем с кодом: {len(codes)}"
    if fresh and not codes:
        text += ". Свежее письмо Epic есть, но код в нём не распознан: пришлите скрин письма разработчику"
    return text


# ---------- запрос ----------
def _errors(payload):
    errors = payload.get("errors") or payload.get("error") or []
    return " ".join(map(str, errors)) if isinstance(errors, (list, tuple)) else str(errors)


def _safe_reason(payload, mailbox):
    """Текст ошибки LZT без адреса и пароля: он уходит владельцу в Telegram."""
    text = _plain(_errors(payload))
    for secret in (mailbox["password"], mailbox["email"]):
        text = text.replace(secret, "[скрыто]")
    text = re.sub(r"\S+@\S+", "[скрыто]", text)
    return " ".join(text.split())[:200]


def _retry_after(response):
    try:
        return min(60.0, max(1.0, float(response.headers["Retry-After"])))
    except (KeyError, ValueError, TypeError, AttributeError):
        pass
    try:
        return min(60.0, max(1.0, float(response.headers["X-RateLimit-Reset"]) - time.time()))
    except (KeyError, ValueError, TypeError, AttributeError):
        return 15.0


def get_letters(mailbox, *, timeout=90, max_attempts=4, retry_delay=2, deadline=None):
    """Письма ящика. max_attempts ограничивает временные сбои, deadline (сек) — всё вместе.

    retry_request повторяется тем же запросом не более 100 раз и не дольше deadline.
    """
    token = os.getenv("LZT_TOKEN", "").strip()
    if not token:
        raise Letters2Fatal("Не задан LZT_TOKEN")
    # locale нужен, чтобы тексты ошибок приходили на одном языке
    params = {"email": mailbox["email"], "password": mailbox["password"], "limit": 50, "locale": "en"}
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
    end = time.monotonic() + (deadline or 180)
    failures = retries = 0
    repeat = False  # повтор того же запроса после retry_request

    def pause(seconds, reason):
        if time.monotonic() + seconds >= end:
            raise Letters2Error(f"{reason}; время ожидания истекло") from None
        time.sleep(seconds)

    def failed(reason):
        nonlocal failures
        failures += 1
        if failures >= max_attempts:
            raise Letters2Error(reason) from None
        pause(retry_delay * failures, reason)

    while True:
        if not repeat or limiter.strict:
            limiter.acquire(end)
        repeat = False
        left = max(1.0, end - time.monotonic())
        # Исключения requests содержат URL с паролем, поэтому дальше идёт только имя типа.
        problem = None
        try:
            response = requests.get(API_URL, params=params, headers=headers,
                                    timeout=(min(10, left), min(timeout, left)))
        except requests.RequestException as exc:
            problem = f"Сетевая ошибка LZT ({type(exc).__name__})"
        if problem:
            failed(problem)
            continue
        status = response.status_code
        try:
            payload = response.json()
        except ValueError:
            payload = None
        if not isinstance(payload, dict):
            if status == 401:
                raise Letters2Fatal("LZT: неверный или просроченный токен (HTTP 401)")
            if status == 429:
                limiter.block(_retry_after(response))
                limiter.slow_down()
            failed(f"LZT вернул не JSON-объект (HTTP {status})")
            continue
        text = _errors(payload).lower()
        if "retry_request" in text:
            retries += 1
            if retries >= RETRY_REQUEST_MAX:
                raise Letters2Error("LZT просит повторить запрос; исчерпан лимит повторов")
            pause(retry_delay, "LZT просит повторить запрос")
            repeat = True
            continue
        if status == 401:
            raise Letters2Fatal("LZT: неверный или просроченный токен (HTTP 401)")
        if status == 403:
            # 403 у этого метода означает не только запрет доступа
            if "letter" in text and "not found" in text or "письм" in text and "не найден" in text:
                return []
            if "not supported" in text or "не поддерж" in text:
                raise Letters2Fatal("Эта почта не поддерживается Letters 2")
            if "checking mail" in text or "проверк" in text:
                failed("LZT не смог проверить почту (пароль неверный или сервис почты недоступен)")
                continue
            raise Letters2Fatal(f"LZT отказал (HTTP 403): {_safe_reason(payload, mailbox) or 'без пояснения'}")
        if status == 429:
            limiter.block(_retry_after(response))
            limiter.slow_down()
            failed("Превышен лимит запросов LZT (HTTP 429)")
            continue
        if status >= 500:
            failed(f"Временная ошибка LZT (HTTP {status})")
            continue
        if not response.ok or text:
            raise Letters2Fatal(f"LZT отклонил запрос (HTTP {status})")
        letters = payload.get("letters")
        if letters is None:
            raise Letters2Error("В ответе LZT отсутствует поле letters")
        return list(letters.values()) if isinstance(letters, dict) else letters


def mailbox(mailbox_id):
    box = mailbox_registry().get(str(mailbox_id).lstrip("#"))
    if not box:
        raise Letters2Fatal(f"Почтовый идентификатор #{mailbox_id} не настроен")
    return box


def find_code(mailbox_id, *, since):
    return extract_epic_code(get_letters(mailbox(mailbox_id)), since)
