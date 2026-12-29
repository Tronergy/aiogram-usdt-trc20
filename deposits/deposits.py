"""Поступления USDT TRC20: окончательные блоки, SQLite, без пропусков и двойных зачислений."""
import asyncio
import logging
import os
import sqlite3

import aiohttp
from bip_utils import Base58Decoder, Bip44, Bip44Changes, Bip44Coins

NODE = os.environ.get("TRON_NODE_URL", "https://tron-rpc.publicnode.com")
API_KEY = os.environ.get("TRONGRID_API_KEY")
USDT = "0xa614f803b6fd780986a42c78ec9c7f77e6ded13c"  # TR7NHqjeKQxGTCi8q8ZY4pL8otSzgjLj6t
TRANSFER = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"

SCHEMA = """
create table if not exists wallets (
    number integer primary key, user_id integer not null unique, address text unique, hex text unique);
create table if not exists deposits (
    id text primary key, user_id integer not null, units integer not null, tx text not null,
    notified integer not null default 0);
create table if not exists state (name text primary key, value integer not null);
"""


def open_db(path: str) -> sqlite3.Connection:
    db = sqlite3.connect(path)
    db.executescript(SCHEMA)
    return db


def address_for_user(db: sqlite3.Connection, xpub: str, user_id: int) -> str:
    row = db.execute("select address from wallets where user_id = ?", (user_id,)).fetchone()
    if row:
        return row[0]
    with db:
        number = db.execute("insert into wallets (user_id) values (?)", (user_id,)).lastrowid
        account = Bip44.FromExtendedKey(xpub, Bip44Coins.TRON)
        address = account.Change(Bip44Changes.CHAIN_EXT).AddressIndex(number).PublicKey().ToAddress()
        raw = Base58Decoder.CheckDecode(address).hex()[2:]
        db.execute("update wallets set address = ?, hex = ? where number = ?", (address, raw, number))
    return address


def balance(db: sqlite3.Connection, user_id: int) -> int:
    query = "select coalesce(sum(units), 0) from deposits where user_id = ?"
    return db.execute(query, (user_id,)).fetchone()[0]


async def ask(http: aiohttp.ClientSession, path: str, body: dict) -> dict:
    headers = {"TRON-PRO-API-KEY": API_KEY} if API_KEY else {}
    async with http.post(f"{NODE}/{path}", json=body, headers=headers) as answer:
        answer.raise_for_status()
        data = await answer.json(content_type=None)
    problem = data.get("error") or data.get("Error")
    if problem:
        raise ValueError(problem)
    return data


async def final_block(http: aiohttp.ClientSession) -> int:
    data = await ask(http, "walletsolidity/getblock", {"detail": False})
    return data["block_header"]["raw_data"]["number"]


async def usdt_transfers(http: aiohttp.ClientSession, first: int, last: int) -> list:
    where = {"address": USDT, "topics": [TRANSFER], "fromBlock": hex(first), "toBlock": hex(last)}
    body = {"jsonrpc": "2.0", "id": 1, "method": "eth_getLogs", "params": [where]}
    return (await ask(http, "jsonrpc", body))["result"]


def read_up_to(logs: list, first: int, last: int, final: int) -> int:
    """Номер блока, до которого ответу узла можно верить."""
    if logs:
        return max(int(log["blockNumber"], 16) for log in logs)
    return last if final - last > 100 else first - 1


def save(db: sqlite3.Connection, logs: list, next_block: int) -> None:
    owners = dict(db.execute("select hex, user_id from wallets"))
    with db:  # зачисления и номер блока пишутся вместе или не пишутся совсем
        for log in logs:
            user_id, units = owners.get(log["topics"][2][-40:]), int(log["data"], 16)
            if user_id and units:
                row = (f"{log['transactionHash']}:{log['logIndex']}", user_id, units, log["transactionHash"])
                db.execute("insert or ignore into deposits (id, user_id, units, tx) values (?, ?, ?, ?)", row)
        db.execute("insert or replace into state values ('next_block', ?)", (next_block,))


async def notify(db: sqlite3.Connection, send) -> None:
    for key, user_id, units in db.execute(
            "select id, user_id, units from deposits where notified = 0").fetchall():
        if await send(user_id, units):
            with db:
                db.execute("update deposits set notified = 1 where id = ?", (key,))


async def watch(db: sqlite3.Connection, send, pause: float = 30) -> None:
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20)) as http:
        while True:
            try:
                final = await final_block(http)
                row = db.execute("select value from state where name = 'next_block'").fetchone()
                first = row[0] if row else final
                while first <= final:
                    last = min(first + 19, final)
                    logs = await usdt_transfers(http, first, last)
                    done = read_up_to(logs, first, last, final)
                    save(db, logs, done + 1)
                    if done < last:
                        break  # узел отстал: остаток прочитаем в следующий раз
                    first = done + 1
                await notify(db, send)
            except Exception as error:  # те же блоки будут прочитаны снова
                logging.warning("Повторим через %s с: %s", pause, error)
            await asyncio.sleep(pause)
