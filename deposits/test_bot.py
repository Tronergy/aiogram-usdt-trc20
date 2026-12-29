"""Нужны Node.js 20+ и pip install pytest. Сеть и деньги не нужны: узел TRON и Telegram здесь ненастоящие."""
import asyncio
import json
import os
import socket
import subprocess
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from aiohttp import web
from aiogram import Bot
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.client.telegram import TelegramAPIServer
from aiogram.methods import GetMe

import deposits
from bot import main

XPUB = ("xpub6D1AabNHCupeiLM65ZR9UStMhJ1vCpyV4XbZdyhMZBiJXALQtmn9p42VTQckoHVn8WNqS7dqnJokZHAHcHGoaQgmv8D45oNUKx6DZMNZBCd")
CUSTOMER = "TPjjvMwjPoDC32V2dGDYTkLH4E5LAtBZ6C"
USER = 777
FLAGS = ("can_", "supports_", "needs_", "has_", "allows_")


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class NodeWithLogs(ThreadingHTTPServer):
    """tron-mock-node не знает eth_getLogs. Этот слой собирает ответ из квитанций, которые он отдаёт."""
    hide_after = None  # имитация узла, который отстал от остальных
    fail = 0

    def logs(self, where):
        found = []
        for number in range(int(where["fromBlock"], 16), int(where["toBlock"], 16) + 1):
            if self.hide_after is not None and number > self.hide_after:
                break
            for receipt in post(self.mock, "walletsolidity/gettransactioninfobyblocknum", num=number) or []:
                for index, log in enumerate(receipt.get("log", [])):
                    found.append({"address": "0x" + log["address"], "topics": ["0x" + topic for topic in log["topics"]],
                                  "data": "0x" + log["data"], "blockNumber": hex(number),
                                  "transactionHash": "0x" + receipt["id"], "logIndex": hex(index)})
        return found


class Handler(BaseHTTPRequestHandler):
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["content-length"])) or "{}")
        status = 200
        if self.path != "/jsonrpc":
            answer = post(self.server.mock, self.path[1:], **body)
        elif self.server.fail:
            self.server.fail -= 1
            status, answer = 429, {"Error": "request credit rate exceeded"}
        else:
            answer = {"jsonrpc": "2.0", "id": 1, "result": self.server.logs(body["params"][0])}
        data = json.dumps(answer).encode()
        self.send_response(status)
        self.send_header("content-length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):
        pass


def post(url, path, **body):
    request = urllib.request.Request(f"{url}/{path}", json.dumps(body).encode(), method="POST")
    return json.load(urllib.request.urlopen(request))


@pytest.fixture(scope="module")
def node():
    port = free_port()
    command = os.environ.get("MOCK_NODE", "npx --yes tron-mock-node").split()
    process = subprocess.Popen([*command, "--port", str(port)], stdout=subprocess.DEVNULL)
    url = f"http://127.0.0.1:{port}"
    for _ in range(100):
        try:
            urllib.request.urlopen(f"{url}/__mock/requests")
            break
        except OSError:
            time.sleep(0.3)
    server = NodeWithLogs(("127.0.0.1", 0), Handler)
    server.mock = url
    threading.Thread(target=server.serve_forever, daemon=True).start()
    deposits.NODE = f"http://127.0.0.1:{server.server_port}"

    def control(action, **body):
        return post(url, f"__mock/{action}", **body)

    control.server = server
    yield control
    server.shutdown()
    process.terminate()


def pay(node, address, amount, **more):
    return node("transfer", token="USDT", to=address, amount=amount, **{"from": CUSTOMER}, **more)


async def one_round(db, sent, times=1):
    async def send(user_id, units):
        sent.append((user_id, units))
        return True
    task = asyncio.create_task(deposits.watch(db, send, pause=0.05))
    await asyncio.sleep(0.4 * times)
    task.cancel()


@pytest.fixture
def db(node, tmp_path):
    node("reset")
    return deposits.open_db(str(tmp_path / "bot.db"))


def test_address_is_stable_and_personal(db):
    first = deposits.address_for_user(db, XPUB, 1)
    assert first == deposits.address_for_user(db, XPUB, 1) == "TSeJkUh4Qv67VNFwY8LaAxERygNdy6NQZK"
    assert deposits.address_for_user(db, XPUB, 2) == "TYJPRrdB5APNeRs4R7fYZSwW3TcrTKw2gx"


def test_only_final_blocks(node, db):
    sent, address = [], deposits.address_for_user(db, XPUB, USER)
    asyncio.run(one_round(db, sent))
    pay(node, address, "25.5")
    node("mine")
    asyncio.run(one_round(db, sent))
    assert sent == [] and deposits.balance(db, USER) == 0
    node("solidify")
    asyncio.run(one_round(db, sent))
    assert sent == [(USER, 25_500_000)]


def test_restart_reads_missed_blocks(node, db, tmp_path):
    sent, address = [], deposits.address_for_user(db, XPUB, USER)
    asyncio.run(one_round(db, sent))
    db.close()
    for amount in ("1", "2", "3"):
        pay(node, address, amount)
        node("mine", count=5)
    node("solidify")
    again = deposits.open_db(str(tmp_path / "bot.db"))
    asyncio.run(one_round(again, sent, times=5))
    assert deposits.balance(again, USER) == 6_000_000 and len(sent) == 3


def test_same_block_twice_credits_once(node, db):
    sent, address = [], deposits.address_for_user(db, XPUB, USER)
    asyncio.run(one_round(db, sent))
    before = db.execute("select value from state").fetchone()[0]
    pay(node, address, "10")
    node("mine")
    node("solidify")
    asyncio.run(one_round(db, sent))
    with db:
        db.execute("update state set value = ?", (before,))
    asyncio.run(one_round(db, sent))
    assert deposits.balance(db, USER) == 10_000_000 and len(sent) == 1


def test_failed_transfer_is_not_money(node, db):
    sent, address = [], deposits.address_for_user(db, XPUB, USER)
    asyncio.run(one_round(db, sent))
    pay(node, address, "10", result="REVERT")
    pay(node, address, "11", result="OUT_OF_ENERGY")
    node("mine")
    node("solidify")
    asyncio.run(one_round(db, sent))
    assert sent == [] and deposits.balance(db, USER) == 0


def test_429_does_not_lose_a_block(node, db):
    sent, address = [], deposits.address_for_user(db, XPUB, USER)
    asyncio.run(one_round(db, sent))
    pay(node, address, "7")
    node("mine")
    node("solidify")
    node.server.fail = 3
    asyncio.run(one_round(db, sent, times=2))
    assert sent == [(USER, 7_000_000)]


def test_empty_answer_of_a_late_node_does_not_lose_a_block(node, db):
    sent, address = [], deposits.address_for_user(db, XPUB, USER)
    asyncio.run(one_round(db, sent))
    known = db.execute("select value from state").fetchone()[0]
    pay(node, address, "8")
    node("mine")
    node("solidify")
    node.server.hide_after = known - 1
    asyncio.run(one_round(db, sent))
    assert sent == []
    node.server.hide_after = None
    asyncio.run(one_round(db, sent))
    assert sent == [(USER, 8_000_000)]


def test_a_long_quiet_time_does_not_stop_the_bot(node, db):
    sent, address = [], deposits.address_for_user(db, XPUB, USER)
    asyncio.run(one_round(db, sent))
    node("mine", count=50)
    pay(node, address, "9")
    node("mine", count=101)
    node("solidify")
    asyncio.run(one_round(db, sent, times=15))
    assert sent == [(USER, 9_000_000)]


def test_whole_bot_with_a_false_telegram(node, tmp_path):
    node("reset")
    messages, updates = [], []

    async def telegram(request):
        method, data = request.path.rsplit("/", 1)[1].lower(), dict(await request.post())
        if method == "getupdates":
            await asyncio.sleep(0.05)
            return web.json_response({"ok": True, "result": [updates.pop(0)] if updates else []})
        if method == "getme":
            flags = {name: False for name in GetMe.__returning__.model_fields if name.startswith(FLAGS)}
            return web.json_response({"ok": True, "result": {**flags, "id": 1, "is_bot": True, "first_name": "b", "username": "b"}})
        messages.append(data["text"])
        return web.json_response({"ok": True, "result": {"message_id": 1, "date": 0, "chat": {"id": USER, "type": "private"}, "text": "x"}})

    def command(number, text):
        updates.append({"update_id": number, "message": {
            "message_id": number, "date": 0, "text": text, "chat": {"id": USER, "type": "private"},
            "from": {"id": USER, "is_bot": False, "first_name": "u"},
            "entities": [{"type": "bot_command", "offset": 0, "length": len(text)}]}})

    async def story():
        app = web.Application()
        app.router.add_route("*", "/{tail:.*}", telegram)
        runner = web.AppRunner(app)
        await runner.setup()
        port = free_port()
        await web.TCPSite(runner, "127.0.0.1", port).start()
        session = AiohttpSession(api=TelegramAPIServer.from_base(f"http://127.0.0.1:{port}"))
        task = asyncio.create_task(main(Bot("1:test", session=session), XPUB, str(tmp_path / "all.db"), 0.05))
        command(1, "/pay")
        await asyncio.sleep(1)
        assert "TSeJkUh4Qv67VNFwY8LaAxERygNdy6NQZK" in messages[0]
        pay(node, "TSeJkUh4Qv67VNFwY8LaAxERygNdy6NQZK", "12.34")
        node("mine")
        node("solidify")
        await asyncio.sleep(1)
        command(2, "/balance")
        await asyncio.sleep(1)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await runner.cleanup()

    asyncio.run(story())
    assert messages[1:] == ["Получили 12.34 USDT. Баланс: 12.34 USDT", "Баланс: 12.34 USDT"]
