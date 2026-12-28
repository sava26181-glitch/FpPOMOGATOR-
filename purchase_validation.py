"""Bounded post-purchase mailbox validation helpers."""
import letters2

DEADLINE = 110  # секунд на всю проверку вместе с очередью к Letters 2


def mail_problem(secret):
    """Return a safe error string, or None when Letters 2 accepts the mailbox."""
    mailbox = letters2.mailbox_from_secret(secret)
    if not mailbox:
        return "в данных аккаунта нет почты с паролем"
    try:
        letters2.get_letters(mailbox, timeout=60, max_attempts=3, retry_delay=2, deadline=DEADLINE)
        return None
    except letters2.Letters2Error as exc:  # тексты этих ошибок не содержат секретов
        return f"проверка Letters 2 не прошла: {str(exc)[:180]}"
    except Exception as exc:
        # Never expose mailbox address, password, or API response body.
        return f"проверка Letters 2 не прошла ({type(exc).__name__})"
