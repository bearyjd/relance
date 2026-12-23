"""The simulated owner's phone, and the fictional people who write to it.

It only reads and appends the simulator's two files: the inbox, which the simulator delivers to
whoever receives, and the outbox, where it records each request to deliver something. Corpus
segments are read from standard input, one JSON object per line.
"""

import argparse
import base64
import hashlib
import json
import sys
import time
from collections import Counter
from datetime import datetime
from pathlib import Path
from uuid import NAMESPACE_URL, uuid5

from fixtures import SELF, Json, data, sent

TAG = "Relance: "
WAIT = 30.0


def person(name: str) -> str:
    """A fictional account, apart from those anything else makes from the same corpus."""
    return str(uuid5(NAMESPACE_URL, "relance-demo:" + name))


def conversation(row: Json) -> Json:
    name, kind = row["conversation_id"], row["conversation"]["type"]
    scope = person(name)
    if kind == "group":
        scope = base64.b64encode(hashlib.sha256(scope.encode()).digest()).decode()
    return {
        "id": scope,
        "type": kind,
        "knowledge": row["conversation"]["knowledge"],
        "title": f"Demo {name}",
    }


def envelope(author: str, name: str, timestamp: int, payload: Json) -> Json:
    return {
        "source": author,
        "sourceNumber": None,
        "sourceUuid": author,
        "sourceName": name,
        "sourceDevice": 1,
        "timestamp": timestamp,
        **payload,
    }


def envelopes(row: Json) -> list[Json]:
    scope = conversation(row)
    group = scope["type"] == "group"
    quoted: dict[str, Json] = {}
    result = []
    for message in row["messages"]:
        mine = message["from"] == "me"
        author = SELF if mine else person(message["from"])
        stamp = int(datetime.fromisoformat(message["ts"]).timestamp() * 1000)
        body = data(stamp, message=message["text"])
        if group:
            body["groupInfo"] = {"groupId": scope["id"], "type": "DELIVER"}
        if message.get("mentions_me"):
            body["mentions"] = [{"uuid": SELF, "start": 0, "length": 1}]
        if "quote" in message:
            body["quote"] = quoted[message["quote"]]
        quoted[message["mid"]] = {"id": stamp, "authorUuid": author, "text": message["text"]}
        if mine:
            written = body if group else sent(scope["id"], **body)
            payload = {"syncMessage": {"sentMessage": written}}
        else:
            payload = {"dataMessage": body}
        name = "Example owner" if mine else f"Demo {message['from']}"
        result.append(envelope(author, name, stamp, payload))
    return result


def note_to_self(text: str) -> Json:
    stamp = time.time_ns() // 1_000_000
    payload = {"syncMessage": {"sentMessage": sent(SELF, **data(stamp, message=text))}}
    return envelope(SELF, "Example owner", stamp, payload)


def arrive(folder: Path, events: list[Json]) -> None:
    with (folder / "inbox.jsonl").open("a", encoding="utf-8") as inbox:
        inbox.write("".join(json.dumps(event) + "\n" for event in events))


def requests(folder: Path) -> list[Json]:
    path = folder / "outbox.jsonl"
    if not path.exists():
        return []
    # A line still being written has no newline yet.
    return [json.loads(line) for line in path.read_text().split("\n")[:-1]]


def to_self(request: Json) -> bool:
    params = request["params"]
    return (
        request["method"] == "send"
        and isinstance(params, dict)
        and params.keys() <= {"noteToSelf", "notifySelf", "message", "account"}
        and params.get("noteToSelf") is True
        and params.get("account", SELF) == SELF
    )


def ask(folder: Path, text: str, answer: str) -> str:
    """Type a Note to Self message and return the first new one that starts with the answer."""
    before = len(requests(folder))
    arrive(folder, [note_to_self(text)])
    deadline = time.monotonic() + WAIT
    while time.monotonic() < deadline:
        for request in requests(folder)[before:]:
            if not to_self(request):
                continue
            message = str(request["params"].get("message", ""))
            if message.startswith(TAG + answer):
                return message
        time.sleep(0.2)
    raise SystemExit(f"No answer to '{text}'")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--folder", type=Path, default=Path("/run/fake-signal"))
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("conversations", "labels", "receive", "audit"):
        commands.add_parser(name)
    say = commands.add_parser("ask")
    say.add_argument("text")
    say.add_argument("answer", help="how the reply begins, after the relay's tag")
    args = parser.parse_args()
    if args.command == "ask":
        print(ask(args.folder, args.text, args.answer))
    elif args.command == "audit":
        record = requests(args.folder)
        others = [request["method"] for request in record if not to_self(request)]
        if others or not record:
            raise SystemExit(f"{len(others)} of {len(record)} requests were not to self: {others}")
        print(f"{len(record)} sends, every one to Note to Self")
    else:
        rows = [json.loads(line) for line in sys.stdin]
        if args.command == "conversations":
            print(json.dumps([conversation(row) for row in rows]))
        elif args.command == "receive":
            events = [event for row in rows for event in envelopes(row)]
            arrive(args.folder, events)
            print(len(events))
        else:
            counts = Counter(
                (table, label["kind"])
                for row in rows
                for table in ("items", "knowledge")
                for label in row["expected"][table]
            )
            for (table, kind), number in sorted(counts.items()):
                print(f"{table}|{kind}|{number}")


if __name__ == "__main__":
    main()
