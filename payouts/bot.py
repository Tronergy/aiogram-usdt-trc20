"""Бот выплат. Ключи читаются только из переменных окружения и в журнал не попадают."""
import asyncio
import logging
import os
import threading
from dataclasses import dataclass, field

from aiogram import Bot, Dispatcher, F
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.client.telegram import TelegramAPIServer
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest, TelegramForbiddenError
from aiogram.filters import Command, CommandObject
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message
from tronpy import Tron
from tronpy.keys import PrivateKey, is_base58check_address
from tronpy.providers import HTTPProvider

from energy import rent
from store import Store, to_units, usdt
from worker import USDT, Rules, Worker, lock_wallet

BUTTONS = {"confirm": "Подтвердить", "cancel": "Отменить", "check": "Проверить ещё раз",
           "refund": "Перевода нет, вернуть сумму"}
HELP = "/payout АДРЕС СУММА — вывести USDT TRC20\n/balance — баланс"


@dataclass(frozen=True)
class Settings:
    admins: tuple
    max_payout: int
    max_day: int
    rules: Rules
    db: str
    node: str
    pause: float
    key: PrivateKey = field(repr=False)
    node_key: str = field(repr=False, default="")


def is_address(text: str) -> bool:
    try:  # tronpy отвечает на опечатку не False, а ошибкой
        return is_base58check_address(text)
    except (ValueError, IndexError):
        return False


def units(name: str, default: str) -> int:
    value = to_units(os.environ.get(name, default))
    if value is None:
        raise SystemExit(f"{name}: число не меньше нуля, до шести знаков после точки")
    return value


def settings_from_environment() -> Settings:
    missing = [name for name in ("BOT_TOKEN", "ADMIN_IDS", "HOT_WALLET_KEY", "TRONERGY_API_KEY")
               if not os.environ.get(name)]
    if missing:
        raise SystemExit("Не заданы переменные: " + ", ".join(missing))
    try:
        key = PrivateKey(bytes.fromhex(os.environ["HOT_WALLET_KEY"]))
    except Exception:
        raise SystemExit("HOT_WALLET_KEY: нужен приватный ключ, 64 шестнадцатеричных знака") from None
    try:
        admins = tuple(int(admin) for admin in os.environ["ADMIN_IDS"].split(","))
    except ValueError:
        raise SystemExit("ADMIN_IDS: нужны числа через запятую") from None
    if_no_energy = os.environ.get("IF_NO_ENERGY", "wait")
    if if_no_energy not in ("wait", "burn"):
        raise SystemExit("IF_NO_ENERGY: wait или burn")
    return Settings(
        admins=admins, max_payout=units("MAX_PAYOUT_USDT", "100"), max_day=units("MAX_DAY_USDT", "500"),
        rules=Rules(if_no_energy, units("BURN_LIMIT_TRX", "0"), float(os.environ.get("ENERGY_WAIT_SECONDS", "180"))),
        db=os.environ.get("BOT_DB", "bot.db"), node=os.environ.get("TRON_NODE_URL", "https://tron-rpc.publicnode.com"),
        pause=float(os.environ.get("PAUSE_SECONDS", "5")), key=key, node_key=os.environ.get("TRONGRID_API_KEY", ""))


def handlers(store: Store, settings: Settings) -> Dispatcher:
    dp = Dispatcher()
    wallet = settings.key.public_key.to_base58check_address()

    @dp.message(Command("start", "help"), F.chat.type == "private")
    async def start(message: Message):
        await message.answer(HELP)

    @dp.message(Command("balance"), F.chat.type == "private")
    async def balance(message: Message):
        await message.answer(f"Баланс: {usdt(store.balance(message.from_user.id))} USDT")

    @dp.message(Command("payout"), F.chat.type == "private")
    async def payout(message: Message, command: CommandObject):
        words = (command.args or "").split()
        if len(words) != 2:
            return await message.answer(HELP)
        recipient, amount = words[0], to_units(words[1])
        if not is_address(recipient) or recipient in (wallet, USDT):
            return await message.answer("Адрес не подходит. Нужен адрес получателя в сети TRON, он начинается с T.")
        if not amount:
            return await message.answer("Сумма должна быть больше нуля, до шести знаков после точки.")
        if amount > settings.max_payout:
            return await message.answer(f"За один раз можно вывести до {usdt(settings.max_payout)} USDT.")
        request = f"{message.chat.id}:{message.message_id}"
        if store.request(request, message.from_user.id, recipient, amount, wallet) is None:
            await message.answer(f"Не хватает USDT. Баланс: {usdt(store.balance(message.from_user.id))} USDT")

    @dp.message(Command("queue"), F.chat.type == "private", F.from_user.id.in_(settings.admins))
    async def queue(message: Message):
        waiting = store.in_state("requested", "queued", "renting", "signed", "refund_check", "unknown")
        for item in waiting[:20]:
            buttons = {"requested": "confirm,cancel", "queued": "cancel", "renting": "cancel", "unknown": "check,refund"}
            text = f"№{item['id']} {item['state']}: {usdt(item['units'])} USDT на {item['recipient']}. {item['note'] or ''}"
            await message.answer(text, reply_markup=keyboard(item["id"], buttons.get(item["state"], "")))
        if not waiting:
            await message.answer("Открытых заявок нет")

    @dp.callback_query(F.data.regexp(r"^(confirm|cancel|check|refund):[0-9]+$"))
    async def press(query: CallbackQuery):
        action, payout_id = query.data.split(":")
        if query.from_user.id not in settings.admins:
            return await query.answer("Это может только администратор")
        logging.info("Администратор %s: %s, заявка №%s", query.from_user.id, action, payout_id)
        if action == "confirm":
            return await query.answer(store.confirm(int(payout_id), settings.max_day))
        if action == "cancel":
            return await query.answer(store.cancel(int(payout_id)))
        item = store.payout(int(payout_id))
        done = item and store.move(item, ("unknown",), "signed" if action == "check" else "refund_check")
        return await query.answer("Проверяем" if done else "Выплата уже обработана")

    return dp


def keyboard(payout_id: int, buttons: str):
    row = [InlineKeyboardButton(text=BUTTONS[name], callback_data=f"{name}:{payout_id}")
           for name in buttons.split(",") if name]
    return InlineKeyboardMarkup(inline_keyboard=[row]) if row else None


async def deliver(bot: Bot, store: Store, pause: float = 1) -> None:
    """Отправляет сообщения из базы. После сбоя Telegram или перезапуска они уйдут позже."""
    while True:
        for row in store.db.execute("select * from messages where sent = 0 order by id limit 20").fetchall():
            try:
                await bot.send_message(row["chat_id"], row["text"],
                                       reply_markup=keyboard(row["payout_id"], row["buttons"] or ""))
            except (TelegramForbiddenError, TelegramBadRequest) as error:
                logging.warning("Сообщение для %s не доставлено: %s", row["chat_id"], error)
            except TelegramAPIError as error:
                logging.warning("Сообщение отправим позже: %s", error)
                break
            with store.saving():
                store.db.execute("update messages set sent = 1 where id = ?", (row["id"],))
        await asyncio.sleep(pause)


def work(settings: Settings, stop: threading.Event) -> None:
    provider = HTTPProvider(settings.node, api_key=settings.node_key or None)
    Worker(Store(settings.db, settings.admins), Tron(provider), settings.key, rent, settings.rules).run(
        stop.is_set, settings.pause)


async def main(bot: Bot, settings: Settings) -> None:
    wallet = settings.key.public_key.to_base58check_address()
    lock = lock_wallet(f"{settings.db}.{wallet}.lock")
    store = Store(settings.db, settings.admins)
    open_states = ("requested", "queued", "renting", "signed", "refund_check", "unknown")
    if any(item["wallet"] != wallet for item in store.in_state(*open_states)):
        raise SystemExit("В базе есть открытые заявки другого кошелька. Закончите их со старым ключом.")
    logging.info("Горячий кошелёк %s", wallet)
    stop = threading.Event()
    worker = asyncio.create_task(asyncio.to_thread(work, settings, stop))
    messages = asyncio.create_task(deliver(bot, store))
    polling = asyncio.create_task(handlers(store, settings).start_polling(bot))
    try:  # если остановилась любая из трёх частей, бот завершается целиком
        await asyncio.wait({polling, worker, messages}, return_when=asyncio.FIRST_COMPLETED)
    finally:
        stop.set()
        polling.cancel()
        messages.cancel()
        results = await asyncio.gather(polling, worker, messages, return_exceptions=True)
        lock.close()
    for problem in results:
        if isinstance(problem, Exception):
            raise problem


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("httpx2").setLevel(logging.WARNING)  # иначе строка на каждый запрос к узлу
    options = settings_from_environment()
    telegram = TelegramAPIServer.from_base(os.environ.get("TELEGRAM_API_URL", "https://api.telegram.org"))
    asyncio.run(main(Bot(os.environ["BOT_TOKEN"], session=AiohttpSession(api=telegram)), options))
