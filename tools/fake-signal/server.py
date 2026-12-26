"""Synthetic, local-only subset of signal-cli's manual receive daemon."""

import argparse
import asyncio
import json
import os
import signal
import socket
import stat
from collections.abc import Iterator
from contextlib import suppress
from itertools import count
from pathlib import Path
from typing import Any

from fixtures import CONTACT, GROUP, SELF, START, Json, data, replay, sent

VERSION = "0.14.11"
# Requests that cannot deliver anything to anyone. Whatever else arrives is recorded for the demo.
DELIVERS_NOTHING = {
    "version",
    "listAccounts",
    "listContacts",
    "listGroups",
    "sendSyncRequest",
    "subscribeReceive",
    "unsubscribeReceive",
}


class RpcError(Exception):
    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code


class Connection:
    def __init__(
        self,
        writer: asyncio.StreamWriter,
        mode: str,
        peers: set["Connection"],
        timestamps: Iterator[int],
        outbox: Path | None = None,
    ) -> None:
        self.writer = writer
        self.mode = mode
        self.subscriptions: dict[int, asyncio.Task[None]] = {}
        self.next_subscription = 0
        self.peers = peers
        self.timestamps = timestamps
        self.outbox = outbox

    def record(self, request: Any) -> None:
        """Note what might deliver something, whether or not this double would run it.

        signal-cli runs a request that has no id, and every member of a batch, so both count.
        What cannot be read as a request counts too: nobody can say that it delivers nothing.
        """
        if self.outbox is None:
            return
        for entry in request if isinstance(request, list) else [request]:
            method, params = None, entry
            if isinstance(entry, dict):
                method, params = entry.get("method"), entry.get("params", {})
            if isinstance(method, str) and method in DELIVERS_NOTHING:
                continue
            with self.outbox.open("a", encoding="utf-8") as outbox:
                outbox.write(json.dumps({"method": method, "params": params}) + "\n")

    async def write(self, **fields: Any) -> None:
        self.writer.write(json.dumps({"jsonrpc": "2.0", **fields}).encode() + b"\n")
        await self.writer.drain()

    async def receive(self, subscription: int, result: Json) -> None:
        await self.write(method="receive", params={"subscription": subscription, "result": result})

    async def run_replay(self, subscription: int) -> None:
        if self.mode == "silent":
            return
        try:
            for event in replay():
                await asyncio.sleep(0.01)
                await self.receive(subscription, event)
            if self.mode == "link-loss":
                await self.receive(
                    subscription,
                    {
                        "account": SELF,
                        "exception": {
                            "type": "AuthorizationFailedException",
                            "message": "Authorization failed",
                        },
                    },
                )
                self.writer.close()
        except ConnectionError:
            return

    async def unsubscribe(self, subscription: int) -> None:
        task = self.subscriptions.pop(subscription, None)
        if task is None:
            raise RpcError(-1, "Unknown subscription id")
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task

    async def dispatch(self, method: str, params: Json) -> Any:
        parameter_names = {
            "version": set(),
            "listAccounts": set(),
            "listContacts": {"account"},
            "listGroups": {"account"},
            "sendSyncRequest": {"account"},
            "subscribeReceive": {"account"},
            "unsubscribeReceive": {"subscription"},
            "send": {"noteToSelf", "notifySelf", "message", "account"},
        }
        if method not in parameter_names:
            raise RpcError(-32601, "Method not found")
        if params.keys() - parameter_names[method] or params.get("account", SELF) != SELF:
            raise RpcError(-32602, "Unexpected parameters")
        if method == "version":
            return {"version": VERSION}
        if self.mode == "unauthorized":
            raise RpcError(-3, "Authorization failed")
        if method == "listAccounts":
            return [{"aci": SELF, "number": None}]
        if method == "listContacts":
            return [{"uuid": CONTACT, "number": None, "name": "Example contact"}]
        if method == "listGroups":
            return [
                {
                    "id": GROUP,
                    "name": "Example planning",
                    "isMember": True,
                    "isBlocked": False,
                    "members": [
                        {"uuid": aci, "number": None, "isAdmin": aci == SELF}
                        for aci in (SELF, CONTACT)
                    ],
                }
            ]
        if method == "sendSyncRequest":
            return {}
        if method == "subscribeReceive":
            subscription = self.next_subscription
            self.next_subscription += 1
            self.subscriptions[subscription] = asyncio.create_task(self.run_replay(subscription))
            return subscription
        if method == "unsubscribeReceive":
            requested = params.get("subscription")
            if type(requested) is not int:
                raise RpcError(-32602, "Expected integer subscription")
            await self.unsubscribe(requested)
            return {}
        return await self.send_to_self(params)

    async def send_to_self(self, params: Json) -> Json:
        if (
            params.get("noteToSelf") is not True
            or type(params.get("notifySelf", False)) is not bool
            or not isinstance(params.get("message"), str)
        ):
            raise RpcError(-32602, "Expected synthetic self-addressed send")
        timestamp = next(self.timestamps)
        message = data(timestamp, message=params["message"])
        payload = (
            {"dataMessage": message}
            if params.get("notifySelf")
            else {"syncMessage": {"sentMessage": sent(SELF, **message)}}
        )
        echo = {
            "account": SELF,
            "envelope": {
                "source": SELF,
                "sourceUuid": SELF,
                "sourceNumber": None,
                "sourceDevice": 1,
                "timestamp": timestamp,
                **payload,
            },
        }
        for peer in tuple(self.peers):
            for subscription in tuple(peer.subscriptions):
                with suppress(ConnectionError):
                    await peer.receive(subscription, echo)
        return {
            "timestamp": timestamp,
            "results": [
                {
                    "recipientAddress": {"uuid": SELF, "number": None, "username": None},
                    "type": "SUCCESS",
                }
            ],
        }

    async def handle(self, line: bytes) -> None:
        request_id = None
        try:
            request = json.loads(line)
        except (ValueError, RecursionError):
            self.record(line.decode(errors="replace"))
            await self.write(id=None, error={"code": -32700, "message": "Parse error"})
            return
        # Before any check, so that a refused or ignored attempt is on record too.
        self.record(request)
        try:
            if not isinstance(request, dict) or request.get("jsonrpc") != "2.0":
                raise RpcError(-32600, "Expected JSON-RPC request")
            request_id = request.get("id")
            if type(request_id) not in (int, str, type(None)):
                request_id = None
                raise RpcError(-32600, "Invalid request id")
            method, params = request.get("method"), request.get("params", {})
            if not isinstance(method, str):
                raise RpcError(-32600, "Expected method")
            if "id" not in request:
                return
            if not isinstance(params, dict):
                raise RpcError(-32602, "Expected object parameters")
            result = await self.dispatch(method, params)
        except RpcError as exc:
            await self.write(id=request_id, error={"code": exc.code, "message": str(exc)})
        else:
            await self.write(id=request_id, result=result)

    async def close(self) -> None:
        for subscription in list(self.subscriptions):
            await self.unsubscribe(subscription)
        self.writer.close()
        with suppress(ConnectionError):
            await self.writer.wait_closed()


async def deliver_inbox(inbox: Path, peers: set[Connection]) -> None:
    """Deliver each envelope appended to the inbox from now on, once somebody is receiving."""
    inbox.touch()
    with inbox.open("rb") as lines:
        lines.seek(0, os.SEEK_END)
        while True:
            line = lines.readline()
            if not line.endswith(b"\n"):
                lines.seek(-len(line), os.SEEK_CUR)
                await asyncio.sleep(0.05)
                continue
            while not any(peer.subscriptions for peer in peers):
                await asyncio.sleep(0.05)
            event = {"account": SELF, "envelope": json.loads(line)}
            for peer in tuple(peers):
                for subscription in tuple(peer.subscriptions):
                    with suppress(ConnectionError):
                        await peer.receive(subscription, event)


async def serve(socket_path: Path, mode: str, phone: Path | None = None) -> None:
    clients: set[asyncio.Task[None]] = set()
    peers: set[Connection] = set()
    timestamps = count(START + 1000)

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        outbox = None if phone is None else phone / "outbox.jsonl"
        connection = Connection(writer, mode, peers, timestamps, outbox)
        peers.add(connection)
        try:
            while True:
                try:
                    line = await reader.readline()
                except ValueError:
                    connection.record("a line over the length limit")
                    return
                if not line:
                    return
                await connection.handle(line)
        except ConnectionError:
            return
        finally:
            peers.discard(connection)
            await connection.close()

    def connect(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.create_task(handle(reader, writer))
        clients.add(task)
        task.add_done_callback(clients.discard)

    # Refuse to replace an existing UNIX socket (including a real daemon's).
    parent = socket_path.parent.stat()
    if parent.st_uid != os.geteuid() or parent.st_mode & 0o077:
        raise ValueError("Socket directory must be private and owned by the current user")
    os.umask(0o077)
    shutdown = asyncio.Event()
    loop = asyncio.get_running_loop()
    for signum in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(signum, shutdown.set)
    with socket.socket(socket.AF_UNIX) as listener:
        listener.bind(str(socket_path))
        bound = socket_path.lstat()
        try:
            server = await asyncio.start_unix_server(connect, sock=listener)
            if phone is not None:
                inbox = asyncio.create_task(deliver_inbox(phone / "inbox.jsonl", peers))
                clients.add(inbox)
                inbox.add_done_callback(clients.discard)
            try:
                await shutdown.wait()
            finally:
                server.close()
                active = tuple(clients)
                for task in active:
                    task.cancel()
                await asyncio.gather(*active, return_exceptions=True)
                await server.wait_closed()
        finally:
            with suppress(FileNotFoundError):
                existing = socket_path.lstat()
                if stat.S_ISSOCK(existing.st_mode) and os.path.samestat(bound, existing):
                    socket_path.unlink()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--socket", type=Path, required=True)
    parser.add_argument(
        "--mode", choices=("replay", "silent", "unauthorized", "link-loss"), default="replay"
    )
    parser.add_argument("--phone", type=Path, help="directory of the simulated phone's files")
    args = parser.parse_args()
    with suppress(KeyboardInterrupt):
        asyncio.run(serve(args.socket, args.mode, args.phone))
