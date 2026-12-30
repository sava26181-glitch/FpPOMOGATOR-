"""Удаление секретов из логов и диагностических сообщений."""
import json
import logging
import os
import re

SECRET_ENV = ("BOT_TOKEN", "GOLDEN_KEY", "DATABASE_URL", "LZT_TOKEN", "DEEPSEEK_API_KEY",
              "TG_API_HASH", "PUSHCUT_URL", "FUNPAY_WITHDRAW_ADDRESS", "SHORTCUT_KEY",
              "TON_SEED", "FRAGMENT_COOKIES")
MASK = "[скрыто]"
PATTERNS = (
    (re.compile(r"(?i)(password|email_password|passwd|token|golden_key|secret)(=|%3D|[\"']?\s*:\s*[\"']?)[^&\s\"']+"),
     r"\1\2" + MASK),
    (re.compile(r"(?i)bearer\s+[\w.~+/=-]+"), "Bearer " + MASK),
    (re.compile(r"/bot\d+:[\w-]+"), "/bot" + MASK),
    (re.compile(r"(?i)(postgres(?:ql)?://)[^\s@]+@"), r"\1" + MASK + "@"),
    # почта:пароль
    (re.compile(r"([\w.+-]+@[\w-]+(?:\.[\w-]+)+):\S+"), r"\1:" + MASK),
)


def _secrets():
    values = [os.getenv(name, "").strip() for name in SECRET_ENV]
    try:
        boxes = json.loads(os.getenv("MAILBOXES_JSON") or "{}")
        values += [str(b.get("password") or "") for b in boxes.values() if isinstance(b, dict)]
    except (ValueError, AttributeError):
        pass
    values += [v for k, v in os.environ.items() if re.fullmatch(r"MAILBOX_\d+_PASSWORD", k)]
    return sorted({v for v in values if len(v) >= 4}, key=len, reverse=True)


def redact(text):
    text = str(text)
    for value in _secrets():
        text = text.replace(value, MASK)
    for pattern, repl in PATTERNS:
        text = pattern.sub(repl, text)
    return text


class RedactingFormatter(logging.Formatter):
    """Чистит готовую строку целиком, включая traceback."""

    def format(self, record):
        return redact(super().format(record))


def setup_logging():
    root = logging.getLogger()
    if not any(isinstance(h.formatter, RedactingFormatter) for h in root.handlers):
        handler = logging.StreamHandler()
        handler.setFormatter(RedactingFormatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
        root.addHandler(handler)
    root.setLevel(logging.INFO)
    # эти библиотеки на INFO пишут полные адреса запросов
    for name in ("httpx", "httpcore", "urllib3"):
        logging.getLogger(name).setLevel(logging.WARNING)
