"""Одна выплата за раз: энергия, подпись, запись, отправка, окончательный блок.

Новый перевод создаётся только из состояний queued и renting. Подписанный перевод бот может лишь отправить ещё раз
тем же самым, с тем же хешем, поэтому дважды сеть его не проведёт.
"""
import json
import logging
import sqlite3
import time
from dataclasses import dataclass
from typing import Callable

from tronpy import Tron
from tronpy.exceptions import TransactionNotFound, TvmError
from tronpy.keys import PrivateKey, to_hex_address
from tronpy.proto import calculate_raw_data_hex, calculate_txid_from_raw_data

from energy import MINIMUM, Rental
from store import Store, usdt

USDT = "TR7NHqjeKQxGTCi8q8ZY4pL8otSzgjLj6t"
TRANSFER = "a9059cbb"  # transfer(address,uint256)
TRANSFER_BYTES = 345
# Публичные узлы отстают друг от друга на минуты, поэтому «перевода нет» верно только с этим запасом.
EXPIRY_MARGIN_MS = 15 * 60_000


@dataclass(frozen=True)
class Rules:
    if_no_energy: str = "wait"  # или burn
    burn_limit_sun: int = 0
    energy_wait: float = 180


def lock_wallet(path: str) -> sqlite3.Connection:
    """Не даёт запустить второй обработчик того же кошелька. Замок снимается сам, когда процесс завершился."""
    lock = sqlite3.connect(path, timeout=0, isolation_level=None)
    try:
        lock.execute("begin exclusive")
    except sqlite3.OperationalError:
        raise SystemExit(f"Кошелёк уже обслуживает другой процесс: занят файл {path}") from None
    return lock


class Worker:
    def __init__(self, store: Store, tron: Tron, key: PrivateKey, rent: Callable[..., Rental], rules: Rules,
                 now: Callable[[], float] = time.time):
        self.store, self.tron, self.key, self.rent, self.rules, self.now = store, tron, key, rent, rules, now
        self.wallet = key.public_key.to_base58check_address()

    def step(self) -> bool:
        """Делает один шаг самой старой выплаты. False: делать нечего."""
        for states, action in ((("signed", "refund_check"), self.follow), (("renting", "queued"), self.prepare)):
            waiting = self.store.in_state(*states)
            if waiting:
                action(waiting[0])
                return True
        return False

    def prepare(self, payout: sqlite3.Row) -> None:
        call = f"{to_hex_address(payout['recipient'])[2:]:0>64}{payout['units']:064x}"
        try:
            needed = self.tron.trigger_constant_contract(
                self.wallet, USDT, "transfer(address,uint256)", call)["energy_used"]
        except TvmError:
            return self.store.hold(payout, "Сеть отклонит такой перевод. Проверьте, хватает ли USDT на кошельке "
                                           "и правильный ли адрес получателя.", "cancel")
        resources = self.tron.get_account_resource(self.wallet)
        prices = {item["key"]: item.get("value", 0) for item in self.tron.get_chain_parameters()}
        missing = max(0, needed - resources.get("EnergyLimit", 0) + resources.get("EnergyUsed", 0))
        bandwidth = max(resources.get("freeNetLimit", 0) - resources.get("freeNetUsed", 0),
                        resources.get("NetLimit", 0) - resources.get("NetUsed", 0))
        cost = 0 if bandwidth >= TRANSFER_BYTES else TRANSFER_BYTES * prices["getTransactionFee"]
        trx = self.tron.get_account(self.wallet).get("balance", 0)

        if missing and trx >= cost:
            payout = self.order_energy(payout, missing)
            burn = missing * prices["getEnergyFee"]
            if not self.may_burn(payout, burn):
                return None
            cost += burn
        if trx < cost:
            return self.store.hold(payout, "На кошельке мало TRX для комиссии сети.", "cancel")
        return self.sign(payout, call, needed * prices["getEnergyFee"] * 6 // 5)

    def order_energy(self, payout: sqlite3.Row, missing: int) -> sqlite3.Row:
        """Заказывает недостающую энергию или читает заказ. Размер записан до первого запроса и больше не меняется."""
        if payout["state"] == "queued":
            energy = max(MINIMUM, missing * 101 // 100)
            self.store.move(payout, ("queued",), "renting", rent_energy=energy, waiting_since=self.now())
            payout = self.store.payout(payout["id"])
        if payout["state"] != "renting" or payout["rental"] in ("delivered", "failed"):
            return payout
        rental = self.rent(self.wallet, payout["rent_energy"], payout["rental_key"], payout["order_id"])
        if (rental.order_id, rental.state) != (payout["order_id"], payout["rental"]):
            self.store.move(payout, ("renting",), "renting", order_id=rental.order_id, rental=rental.state)
            payout = self.store.payout(payout["id"])
        if rental.state == "failed":
            self.store.hold(payout, f"Аренда энергии не удалась: {rental.reason}.", "cancel")
        if rental.state == "refused":
            self.store.hold(payout, f"Поставщик энергии ответил: {rental.reason}. Бот повторяет тот же запрос.", "cancel")
        return self.store.payout(payout["id"])

    def may_burn(self, payout: sqlite3.Row, burn: int) -> bool:
        late = payout["state"] == "renting" and self.now() - payout["waiting_since"] > self.rules.energy_wait
        if payout["state"] != "renting" or not (late or payout["rental"] == "failed"):
            return False
        if self.rules.if_no_energy == "burn" and burn <= self.rules.burn_limit_sun:
            return True
        if not payout["note"]:
            self.store.hold(payout, "Энергии на кошельке не хватает. Выплата продолжится, когда энергия придёт.",
                            "cancel")
        return False

    def sign(self, payout: sqlite3.Row, call: str, fee_limit: int) -> None:
        transaction = (self.tron.get_contract(USDT).functions.transfer(payout["recipient"], payout["units"])
                       .with_owner(self.wallet).fee_limit(fee_limit).build())
        # Байты и хеш прислал узел. Считаем их сами, иначе чужой узел мог бы дать на подпись другой перевод.
        raw = transaction.to_json()["raw_data"]
        expected = {"owner_address": to_hex_address(self.wallet), "contract_address": to_hex_address(USDT),
                    "data": TRANSFER + call, "call_value": 0, "call_token_value": 0, "token_id": 0}
        if (raw["contract"][0]["parameter"]["value"] != expected
                or transaction.raw_data_hex != calculate_raw_data_hex(raw)
                or transaction.txid != calculate_txid_from_raw_data(raw)):
            raise ValueError("Узел вернул не тот перевод, подписывать его нельзя")
        signed = transaction.sign(self.key).to_json()
        if self.store.move(payout, ("queued", "renting"), "signed", txid=signed["txID"], signed_tx=json.dumps(signed),
                           expiration=signed["raw_data"]["expiration"], note=None):
            self.broadcast(self.store.payout(payout["id"]))

    def broadcast(self, payout: sqlite3.Row) -> None:
        answer = self.tron.provider.make_request("wallet/broadcasttransaction", json.loads(payout["signed_tx"]))
        if not answer.get("result") and answer.get("code") != "DUP_TRANSACTION_ERROR":
            reason = answer.get("code") or answer.get("Error") or "без причины"
            self.store.hold(payout, f"Узел не принял перевод {payout['txid']}: {reason}. Бот проверяет, не попал ли он "
                                    "в блок раньше.")

    def follow(self, payout: sqlite3.Row) -> None:
        number, txid = payout["id"], payout["txid"]
        # Сначала время, потом поиск: иначе перевод мог бы попасть в блок между двумя вопросами.
        final_time = self.tron.get_latest_solid_block()["block_header"]["raw_data"]["timestamp"]
        try:
            receipt = self.tron.get_solid_transaction_info(txid)
        except TransactionNotFound:
            receipt = None
        amount, link = usdt(payout["units"]), f"https://tronscan.org/#/transaction/{txid}"
        here = (payout["state"],)
        if receipt and receipt.get("result") == "FAILED":
            reason = receipt["receipt"].get("result", "FAILED")
            self.store.move(payout, here, "failed", note=reason,
                            user=f"Выплата №{number} не прошла. {amount} USDT снова на балансе.",
                            admins=f"Выплата №{number} не прошла: {reason}. USDT остались на кошельке, сумма возвращена "
                                   f"на баланс пользователя. {link}")
        elif receipt and receipt["receipt"].get("result") == "SUCCESS":
            self.store.move(payout, here, "paid", note=None, user=f"Выплата №{number}: {amount} USDT отправлены. {link}",
                            admins=f"Выплата №{number} завершена. {link}")
        elif receipt:
            self.unknown(payout, "Узел ответил непонятно")
        elif final_time <= payout["expiration"] + EXPIRY_MARGIN_MS:
            if payout["state"] == "signed" and self.now() * 1000 < payout["expiration"]:
                self.broadcast(payout)
        elif payout["state"] == "refund_check":
            self.store.move(payout, here, "cancelled",
                            user=f"Выплата №{number} не прошла. {amount} USDT снова на балансе.")
        else:
            self.unknown(payout, "Срок перевода истёк, в блоках узел его не видит")

    def unknown(self, payout: sqlite3.Row, reason: str) -> None:
        self.store.move(payout, (payout["state"],), "unknown", note=reason, buttons="check,refund",
                        admins=f"Выплата №{payout['id']} остановлена. {reason}. Проверьте хеш на другом узле или в "
                               f"Tronscan: https://tronscan.org/#/transaction/{payout['txid']}")

    def run(self, stopped: Callable[[], bool], pause: float) -> None:
        failures = 0
        while not stopped():
            try:
                self.step()
                failures = 0
            except Exception as error:  # состояние записано, следующий шаг начнёт с него
                failures += 1
                logging.warning("Повторим через %s с: %s: %s", pause, type(error).__name__, error)
                if failures == 10:
                    with self.store.saving():
                        self.store.tell_admins(f"Выплаты стоят, десять ошибок подряд: {type(error).__name__}. "
                                               "Подробности в журнале бота.")
            time.sleep(pause)
