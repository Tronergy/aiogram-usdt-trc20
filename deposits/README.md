# Приём USDT TRC20 в боте на aiogram 3

Бот выдаёт каждому пользователю свой адрес, читает окончательные блоки TRON и зачисляет USDT в SQLite. Пропущенные во время остановки блоки он дочитывает сам, повтор одного блока баланс не меняет.

```
pip install -r requirements.txt
export BOT_TOKEN="..."   # от @BotFather
export TRON_XPUB="..."   # публичный ключ аккаунта, не сид-фраза
python bot.py
```

Без настройки бот читает PublicNode. Для постоянной работы возьмите бесплатный ключ TronGrid:

```
export TRON_NODE_URL="https://api.trongrid.io"
export TRONGRID_API_KEY="..."
```

Тесты не обращаются к сети TRON и Telegram. Нужен Node.js 20 или новее:

```
pip install pytest
python -m pytest
```

Запускайте одну копию бота. Адреса начинаются с номера 1: адрес с номером 0 остаётся вам.
