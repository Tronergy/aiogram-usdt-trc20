"""Аренда энергии у Tronergy. Для другого поставщика замените функцию rent, остальной код о Tronergy не знает."""
import os
from typing import NamedTuple, Optional

from tronergy import Tronergy, TronergyError

MINIMUM = 32_000  # меньше Tronergy не сдаёт


class Rental(NamedTuple):
    order_id: Optional[str]
    state: str  # waiting, delivered, failed или refused: заказ не принят, его можно повторить
    reason: str = ""


_client = None


def client() -> Tronergy:
    global _client
    if _client is None:
        url = os.environ.get("TRONERGY_API_URL", "https://apiv2.tronergy.io/api")
        _client = Tronergy(os.environ["TRONERGY_API_KEY"], base_url=url)
    return _client


def rent(address: str, energy: int, key: str, order_id: Optional[str]) -> Rental:
    """Заказывает энергию на address или, если order_id известен, читает заказ.

    Бот вызывает функцию много раз с тем же key. Повтор с тем же ключом не должен покупать энергию второй раз.
    """
    try:
        if order_id is None:
            return Rental(client().rent_energy(address, energy, idempotency_key=key).operation_id, "waiting")
        order = client().operation(order_id)
    except TronergyError as error:
        return Rental(order_id, "refused", error.code)
    if order.status == "completed":
        return Rental(order_id, "delivered")
    if order.status in ("failed", "voided", "expired"):
        return Rental(order_id, "failed", order.error_code or order.status)
    return Rental(order_id, "waiting")
