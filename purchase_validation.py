"""Bounded post-purchase mailbox validation helpers."""
import letters2


def mail_problem(secret):
    """Return a safe error string, or None when Letters 2 accepts the mailbox."""
    parts = str(secret or "").rsplit(":", 2)
    if len(parts) != 3 or "@" not in parts[1] or parts[2] in ("", "—"):
        return "в данных аккаунта нет почты с паролем"
    try:
        letters2.get_letters({"email": parts[1], "password": parts[2]},
                             timeout=10, max_attempts=2, retry_delay=0.5)
        return None
    except Exception as exc:
        # Never expose mailbox address, password, or API response body.
        return f"проверка Letters 2 не прошла ({type(exc).__name__}): {str(exc)[:180]}"
