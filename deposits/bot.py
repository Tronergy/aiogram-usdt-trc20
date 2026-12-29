import asyncio
import logging
import os
from decimal import Decimal

from aiogram import Bot, Dispatcher
from aiogram.exceptions import TelegramAPIError, TelegramForbiddenError
from aiogram.filters import Command
from aiogram.types import Message

from deposits import address_for_user, balance, open_db, watch


def usdt(units: int) -> str:
    return f"{Decimal(units) / 1_000_000:f}"


async def main(bot: Bot, xpub: str, path: str = "bot.db", pause: float = 30) -> None:
    db = open_db(path)
    dp = Dispatcher()

    @dp.message(Command("start", "pay"))
    async def pay(message: Message):
        address = address_for_user(db, xpub, message.from_user.id)
        await message.answer(
            f"Ваш адрес для USDT в сети TRON (TRC20):\n<code>{address}</code>\n"
            "Зачислим сумму, которая придёт на адрес, обычно через минуту-полторы после перевода.",
            parse_mode="HTML")

    @dp.message(Command("balance"))
    async def show_balance(message: Message):
        await message.answer(f"Баланс: {usdt(balance(db, message.from_user.id))} USDT")

    async def send(user_id: int, units: int) -> bool:
        try:
            await bot.send_message(user_id, f"Получили {usdt(units)} USDT. Баланс: {usdt(balance(db, user_id))} USDT")
        except TelegramForbiddenError:
            return True  # бота заблокировали: деньги зачислены, писать некому
        except TelegramAPIError as error:
            logging.warning("Сообщение отправим позже: %r", error)
            return False
        return True

    watcher = asyncio.create_task(watch(db, send, pause))
    try:
        await dp.start_polling(bot)
    finally:
        watcher.cancel()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    asyncio.run(main(Bot(os.environ["BOT_TOKEN"]), os.environ["TRON_XPUB"]))
