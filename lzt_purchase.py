"""Pure pre-purchase validation flow for the documented LZT Market API."""
from typing import Callable, Any


class PreflightError(RuntimeError):
    pass


def preflight_item(item_id: int, expected_price: float,
                   api_call: Callable[..., dict], price_of: Callable[[dict], float]) -> dict:
    """GET listing -> check-account -> GET listing; never buys anything.

    This checks the marketplace account validity endpoint and listing consistency.
    It cannot prove third-party mailbox login; that needs mailbox credentials and
    must be checked separately through Letters 2 after purchase.
    """
    current = api_call("GET", f"/{item_id}")
    item = current.get("item") if isinstance(current, dict) else None
    if not isinstance(item, dict):
        raise PreflightError("LZT не вернул карточку лота перед проверкой")
    if str(item.get("item_id", item_id)) != str(item_id):
        raise PreflightError("LZT вернул другой ID лота")
    current_price = price_of(item)
    if current_price != float(expected_price):
        raise PreflightError("Цена лота изменилась до покупки; требуется повторный поиск")

    checked = api_call("POST", f"/{item_id}/check-account", retry=True)
    # api_call возвращает управление только после HTTP 2xx и корректного JSON
    # без поля errors; тело успешного ответа может быть пустым объектом.
    if not isinstance(checked, dict):
        raise PreflightError("Проверка валидности LZT вернула неверный формат JSON")

    latest_response = api_call("GET", f"/{item_id}")
    latest = latest_response.get("item") if isinstance(latest_response, dict) else None
    if not isinstance(latest, dict) or str(latest.get("item_id", item_id)) != str(item_id):
        raise PreflightError("Лот исчез после проверки валидности")
    if price_of(latest) != current_price:
        raise PreflightError("Цена изменилась во время проверки; покупка отменена")
    return latest
