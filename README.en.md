# USDT TRC20 deposits and payouts in an aiogram 3 bot

English | [Русский](README.md)

Two Python bots that share one SQLite database. The code comments and bot messages are in Russian.

- [deposits/](deposits) gives each user an address and credits USDT after the final block.
- [payouts/](payouts) sends USDT. The user asks, an administrator confirms, the bot rents only the energy that the hot wallet is missing, waits until it is on the address, signs, saves the transaction ID and the signed transaction, and broadcasts.

A payout has one idempotency key, saved before the first API call. After a crash or a timeout the bot continues the same payout. It sends the same signed transaction again and never builds a second one. If the transfer is not found 15 minutes after its expiration, the payout stops and an administrator decides.

```sh
git clone https://github.com/Tronergy/aiogram-usdt-trc20 && cd aiogram-usdt-trc20/payouts
python3.12 -m venv .venv && . .venv/bin/activate && pip install -r requirements.txt
cp .env.example .env && chmod 600 .env
nano .env
set -a && . ./.env && set +a && python bot.py
```

It runs on TRON mainnet and moves real funds. Start with small limits. The balance at Tronergy is prepaid and cannot be withdrawn.

The bot does no identity check and no AML check, and it does not answer whether you need a licence. The tests need no network, no Telegram and no money: see [Тесты](README.md#тесты). We have not run it with the real Telegram or with real money.

Made by [Tronergy](https://tronergy.io), a TRON energy rental service. To use another energy provider, replace the function `rent` in [energy.py](payouts/energy.py). MIT licence.

Only need payouts, as one container with a volume for the database? Use [usdt-trc20-payout-bot](https://github.com/Tronergy/usdt-trc20-payout-bot).
