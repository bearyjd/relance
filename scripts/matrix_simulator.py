"""A small in-process Matrix homeserver for the bridge adapter. All of its data is made up.

It serves the three reads the adapter uses, records every request, and refuses anything that is
not a GET. It is not a model of a real homeserver.
"""

import json
from typing import Any
from urllib.parse import unquote

import httpx2

ORIGIN = "http://simulator"
OWNER_USER = "@owner:example.test"
BOT = "@whatsappbot:example.test"
DANA = "@whatsapp_dana:example.test"
ROBIN = "@whatsapp_robin:example.test"
API = "/_matrix/client/v3"


class Homeserver:
    def __init__(self) -> None:
        self.events: list[tuple[int, str, dict[str, Any]]] = []
        self.names: dict[str, str] = {DANA: "Dana Example", ROBIN: "Robin Example"}
        self.requests: list[tuple[str, str, dict[str, str]]] = []
        self.timeline_limit = 100
        self.page_size = 100
        self.status = 200
        self.transport = httpx2.MockTransport(self.handle)

    def add(self, room: str, event: dict[str, Any]) -> str:
        position = len(self.events) + 1
        event = {"event_id": f"$event{position}", **event}
        self.events.append((position, room, event))
        return str(event["event_id"])

    def message(self, room: str, sender: str, body: str, stamp: int, **content: Any) -> str:
        return self.add(
            room,
            {
                "type": "m.room.message",
                "sender": sender,
                "origin_server_ts": stamp,
                "content": {"msgtype": "m.text", "body": body, **content},
            },
        )

    def edit(self, room: str, sender: str, target: str, body: str, stamp: int) -> str:
        return self.message(
            room,
            sender,
            f"* {body}",
            stamp,
            **{
                "m.new_content": {"msgtype": "m.text", "body": body},
                "m.relates_to": {"rel_type": "m.replace", "event_id": target},
            },
        )

    def redact(
        self, room: str, target: str, stamp: int, sender: str = DANA, reason: str | None = None
    ) -> str:
        content = {"redacts": target} | ({} if reason is None else {"reason": reason})
        return self.add(
            room,
            {
                "type": "m.room.redaction",
                "sender": sender,
                "origin_server_ts": stamp,
                "content": content,
            },
        )

    def handle(self, request: httpx2.Request) -> httpx2.Response:
        raw = request.url.raw_path.decode("ascii").partition("?")[0]
        params = dict(request.url.params)
        self.requests.append((request.method, raw, params))
        if request.method != "GET":
            return httpx2.Response(405)
        if self.status != 200:
            return httpx2.Response(self.status)
        parts = [unquote(part) for part in raw.removeprefix(f"{API}/").split("/")]
        if parts == ["sync"]:
            return self._json(self._sync(params.get("since")))
        if len(parts) == 3 and parts[0] == "rooms" and parts[2] == "messages":
            return self._json(self._history(parts[1], params))
        if len(parts) == 5 and parts[2:4] == ["state", "m.room.member"]:
            name = self.names.get(parts[4])
            if name is None:
                return httpx2.Response(404)
            return self._json({"membership": "join", "displayname": name})
        return httpx2.Response(404)

    @staticmethod
    def _json(value: object) -> httpx2.Response:
        return httpx2.Response(200, content=json.dumps(value).encode())

    def _sync(self, since: str | None) -> dict[str, Any]:
        after = 0 if since is None else int(since[1:])
        rooms: dict[str, list[tuple[int, dict[str, Any]]]] = {}
        for position, room, event in self.events:
            if position > after:
                rooms.setdefault(room, []).append((position, event))
        joined = {}
        for room, found in rooms.items():
            shown = found[-self.timeline_limit :]
            joined[room] = {
                "timeline": {
                    "events": [event for _, event in shown],
                    "limited": len(shown) < len(found),
                    "prev_batch": f"t{shown[0][0] - 1}",
                }
            }
        return {"next_batch": f"s{len(self.events)}", "rooms": {"join": joined}}

    def _history(self, room: str, params: dict[str, str]) -> dict[str, Any]:
        newest = int(params["from"][1:])
        oldest = int(params.get("to", "s0")[1:])
        types = json.loads(params["filter"])["types"]
        found = [
            (position, event)
            for position, name, event in reversed(self.events)
            if name == room and oldest < position <= newest and event["type"] in types
        ]
        page = found[: self.page_size]
        answer: dict[str, Any] = {"chunk": [event for _, event in page]}
        if len(found) > len(page):
            answer["end"] = f"t{page[-1][0] - 1}"
        return answer
