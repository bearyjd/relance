"""Invariant 1 and P4-06: the tree holds no way to send to WhatsApp or Matrix.

Three static checks over everything that ships: no messaging client library, no send address of
either network, and no code that can write to a network or start a program outside the places
listed here. A write is seen whether it is called directly or handed to another function, as with
`asyncio.to_thread`. A new reader of Matrix events passes as long as it calls GET requests
directly. This guards against a send path being added by change or by mistake. It cannot stop code
written to hide from it.
"""

import ast
import json
import re
import tomllib
from collections.abc import Iterator
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
CODE = ("relance", "tools", "scripts")
SUFFIXES = {".py", ".html", ".css", ".sql", ".json"}
SKIPPED = {"__pycache__", "node_modules"}

LIBRARY = re.compile(
    r"matrix|mautrix|whatsapp|whatsmeow|baileys|yowsup|neonize|heyoo|twilio|pywhatkit"
    r"|^(nio|pywa|wacli|venom-bot)$",
    re.IGNORECASE,
)
# Reading paths such as `joined_rooms` or a room's `state` stay allowed: writing state needs a PUT,
# which the operation check catches.
ADDRESS = re.compile(
    r"(_matrix/|/rooms/)[^\s\"']*/(send|sendToDevice|redact|invite|join|createRoom)(?![a-z_])"
    r"|room_send|send_?message_?event"
    r"|graph\.facebook\.com|(api|web|chat)\.whatsapp\.com|\bwa\.me/|whatsapp://|s\.whatsapp\.net",
    re.IGNORECASE,
)
# A program or module that names one of these may be a bridge to it.
NAMES = re.compile("whatsapp|matrix|wacli", re.IGNORECASE)

# Calls that put bytes on a network or a socket.
WRITES = {
    "post",
    "put",
    "patch",
    "delete",
    "send",
    "sendall",
    "sendto",
    "send_bytes",
    "send_json",
    "send_text",
    "build_request",
    "urlopen",
    "open_connection",
    "open_unix_connection",
    "create_connection",
    "create_unix_connection",
    "handle_request",
    "handle_async_request",
    "sendmsg",
    "sock_sendall",
    "sock_sendto",
}
STARTS = {
    "create_subprocess_exec",
    "create_subprocess_shell",
    "subprocess_exec",
    "subprocess_shell",
    "popen",
    "system",
    "posix_spawn",
    "posix_spawnp",
}
STARTS |= {f"exec{suffix}" for suffix in ("l", "le", "lp", "lpe", "v", "ve", "vp", "vpe")}
STARTS |= {f"spawn{suffix}" for suffix in ("l", "le", "lp", "lpe", "v", "ve", "vp", "vpe")}
NETWORK_MODULES = {
    "aiohttp",
    "ftplib",
    "http.client",
    "httpcore",
    "requests",
    "smtplib",
    "socket",
    "urllib.request",
    "urllib3",
    "xmlrpc.client",
    "websocket",
    "websockets",
}
PROCESS_MODULES = {"ctypes", "pty", "subprocess"}

# Where the tree writes to a network today, and nowhere else.
NETWORK = {
    "relance/extraction/egress.py": {"import socket", "open_connection"},
    "relance/extraction/fake.py": {"send"},  # A permit's callback, not a connection.
    "relance/extraction/http_providers.py": {"stream"},
    "relance/extraction/runner.py": {"import socket", "open_unix_connection"},
    "relance/knowledge/proposals.py": {"request"},  # A data field, not a method.
    "relance/relay/gateway/app.py": {"send"},  # The send token and the route's own method.
    "relance/relay/gateway/link_health.py": {"post"},
    "relance/relay/gateway/signal.py": {"open_unix_connection"},
    "relance/relay/service.py": {"post"},
    "tools/fake-signal/server.py": {"import socket"},
}
# Where it starts a program, which could send on its behalf.
PROCESS = {
    "relance/deploy.py": {"execv"},
    "relance/extraction/runner.py": {"create_subprocess_exec"},
    "relance/web/search.py": {"import subprocess"},
}


def shipped() -> Iterator[Path]:
    for folder in CODE:
        for path in sorted((ROOT / folder).rglob("*")):
            if path.is_file() and not SKIPPED & set(path.parts):
                yield path
    yield from sorted([*ROOT.glob("compose*"), *ROOT.glob("Containerfile*")])


def imported(tree: ast.AST) -> Iterator[str]:
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            yield from (alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            yield node.module
            yield from (f"{node.module}.{alias.name}" for alias in node.names)


def operations(source: str) -> set[str]:
    """Name every way this module could write to a network or start a program."""
    tree = ast.parse(source)
    decorators: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
            for decorator in node.decorator_list:
                decorators.add(id(decorator))
                if isinstance(decorator, ast.Call):
                    decorators.add(id(decorator.func))
    calls = {id(node.func): node for node in ast.walk(tree) if isinstance(node, ast.Call)}
    found = {
        f"import {name}" for name in imported(tree) if name in NETWORK_MODULES | PROCESS_MODULES
    }
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            names = WRITES | STARTS
            if (node.module or "").startswith("httpx"):
                names |= {"request", "stream"}
            found |= {alias.name for alias in node.names if alias.name in names}
        if id(node) in decorators:
            continue
        # A method counts wherever it is read, since it can be passed on and called elsewhere. A
        # bare name counts when it is called: its import or the attribute it came from is seen.
        if isinstance(node, ast.Attribute) and isinstance(node.ctx, ast.Load):
            name = node.attr
        elif isinstance(node, ast.Name) and id(node) in calls:
            name = node.id
        else:
            if isinstance(node, ast.Call):
                found |= looked_up(node) & (WRITES | STARTS | {"request", "stream"})
            continue
        if name in WRITES | STARTS:
            found.add(name)
        elif name in {"request", "stream"}:
            call = calls.get(id(node))
            if call is None:
                found.add(name)
                continue
            # Without a method, `stream` reads an incoming body. GET and HEAD only read.
            keywords = [word.value for word in call.keywords if word.arg in ("method", None)]
            for method in (call.args[:1] or keywords)[:1]:
                if not (isinstance(method, ast.Constant) and method.value in ("GET", "HEAD")):
                    found.add(name)
    return found


def looked_up(call: ast.Call) -> set[str]:
    """The method a call fetches by its name, as `getattr(client, "post")` does."""
    name = getattr(call.func, "id", getattr(call.func, "attr", None))
    position = {"getattr": 1, "methodcaller": 0}.get(str(name))
    if position is None:
        return set()
    return {
        argument.value
        for argument in call.args[position : position + 1]
        if isinstance(argument, ast.Constant) and isinstance(argument.value, str)
    }


def rendered(node: ast.AST) -> str:
    """A string as it would be built, with `x` for each part known only when it runs."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        return "".join(rendered(value) for value in node.values)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return rendered(node.left) + rendered(node.right)
    return "x"


def strings(tree: ast.AST) -> Iterator[str]:
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant | ast.JoinedStr | ast.BinOp):
            yield rendered(node)


def problems(path: str, text: str) -> list[str]:
    found = []
    tree = ast.parse(text) if path.endswith(".py") else None
    built = list(strings(tree)) if tree else []
    # A template's `{{ room }}` is one part of an address, like a placeholder in Python.
    for candidate in [re.sub(r"\{\{.*?\}\}", "x", text), *built]:
        if address := ADDRESS.search(candidate):
            found.append(f"send address {address[0]!r}")
            break
    if tree is None:
        return found
    found += [
        f"library {name}" for name in imported(tree) if LIBRARY.search(name.partition(".")[0])
    ]
    used = operations(text)
    allowed = NETWORK.get(path, set()) | PROCESS.get(path, set())
    found += [f"unlisted operation {name}" for name in sorted(used - allowed)]
    if path in NETWORK and NAMES.search(text):
        found.append("a module that writes to the network names WhatsApp or Matrix")
    # Strings only: a comment may explain what a launcher is for.
    if path in PROCESS and any(NAMES.search(value) for value in built):
        found.append("a module that starts programs names WhatsApp or Matrix")
    return found


def declared() -> set[str]:
    project = tomllib.loads((ROOT / "pyproject.toml").read_text())
    requirements = list(project["project"]["dependencies"])
    for group in project.get("dependency-groups", {}).values():
        requirements += [entry for entry in group if isinstance(entry, str)]
    for group in project["project"].get("optional-dependencies", {}).values():
        requirements += group
    names = {re.split(r"[^A-Za-z0-9._-]", entry, maxsplit=1)[0] for entry in requirements}
    locked = tomllib.loads((ROOT / "uv.lock").read_text())
    names |= {package["name"] for package in locked["package"]}
    for manifest in (ROOT / "tools").rglob("package.json"):
        if not SKIPPED & set(manifest.parts):
            names |= set(json.loads(manifest.read_text()).get("dependencies", {}))
    return names


def test_no_whatsapp_or_matrix_send_path() -> None:
    paths = list(shipped())
    names = {path.relative_to(ROOT).as_posix() for path in paths}
    # A moved tree or file must not leave this check comparing against nothing.
    assert len(names) > 80 and {*NETWORK, *PROCESS} <= names
    found = {
        name: issues
        for path, name in ((path, path.relative_to(ROOT).as_posix()) for path in paths)
        if (issues := problems(name, path.read_text(encoding="utf-8")))
    }
    assert found == {}


def test_only_checked_kinds_of_file_ship() -> None:
    # A sidecar in another language would get past the checks above.
    unchecked = [
        path.relative_to(ROOT).as_posix()
        for folder in CODE
        for path in (ROOT / folder).rglob("*")
        if path.is_file()
        and not SKIPPED & set(path.parts)
        and path.suffix not in SUFFIXES
        and path.name != "Containerfile"
    ]
    assert unchecked == []


def test_no_messaging_library_is_declared() -> None:
    names = declared()
    assert "fastapi" in names
    assert not {name for name in names if LIBRARY.search(name)}


@pytest.mark.parametrize(
    "path,source",
    [
        ("relance/bridge.py", "from nio import AsyncClient"),
        ("relance/bridge.py", "import mautrix.client"),
        ("relance/bridge.py", "from neonize.client import NewClient"),
        ("relance/bridge.py", "async def f(c):\n    await c.put('/x', json={})"),
        ("relance/bridge.py", "async def f(c):\n    await c.post('/x', json={})"),
        ("relance/bridge.py", "def f(c):\n    c.request('PUT', '/x')"),
        ("relance/bridge.py", "def f(c, verb):\n    c.stream(verb, '/x')"),
        ("relance/bridge.py", "def f(c):\n    c.request(method='PUT', url='/x')"),
        ("relance/bridge.py", "def f(c, options):\n    c.request(**options)"),
        ("relance/bridge.py", "from httpx2 import post"),
        ("relance/bridge.py", "import socket"),
        ("relance/bridge.py", "import subprocess"),
        ("relance/bridge.py", "URL = '/_matrix/client/v3/rooms/{room}/send/m.room.message/1'"),
        ("relance/bridge.py", "client.room_send(room, 'm.room.message', {})"),
        ("relance/web/templates/item.html", '<a href="https://wa.me/?text=hi">Reply</a>'),
        ("relance/relay/service.py", "async def f(c):\n    await c.post('/whatsapp/send')"),
        ("relance/ingest/whatsapp_import.py", "def f(c):\n    c.send(b'x')"),
        # A write handed to another function, aliased or looked up by name.
        ("relance/bridge.py", "async def f(u):\n    await asyncio.to_thread(httpx2.put, u)"),
        ("relance/bridge.py", "async def f(u):\n    await asyncio.to_thread(httpx2.post, u)"),
        ("relance/bridge.py", "async def f(c, u):\n    await retry(c.post, u)"),
        ("relance/bridge.py", "def f(c, u):\n    partial(c.post, u)()"),
        ("relance/bridge.py", "def f(u):\n    submit = httpx2.post\n    submit(u)"),
        ("relance/bridge.py", "async def f(c, u):\n    await to_thread(c.request, 'PUT', u)"),
        ("relance/bridge.py", "def f(c, u):\n    partial(c.stream, 'POST', u)"),
        ("relance/bridge.py", "def f(c, u):\n    getattr(c, 'post')(u)"),
        ("relance/bridge.py", "def f(c, u):\n    methodcaller('post', u)(c)"),
        ("relance/bridge.py", "from os import system as s"),
        ("relance/bridge.py", "from asyncio import create_subprocess_exec as start"),
        # A room address built from parts.
        (
            "relance/relay/service.py",
            "u = f\"{base}/_matrix/client/v3/rooms/{quote(room, safe='')}/send/m.room.message/1\"",
        ),
        (
            "relance/relay/service.py",
            "u = (f\"{base}/rooms/{quote(room, safe='')}\"\n     '/send/m.room.message/1')",
        ),
        ("relance/relay/service.py", "u = base + '/rooms/' + quote(room, safe='') + '/send/x'"),
        ("relance/web/templates/item.html", '<a href="/rooms/{{ room }}/send/x">Reply</a>'),
        # A send through another program, from a new module or one that already starts programs.
        ("relance/bridge.py", "os.spawnlp(os.P_WAIT, 'tool', 'tool', 'send')"),
        ("relance/bridge.py", "os.posix_spawnp('tool', ['tool'], {})"),
        ("relance/bridge.py", "async def f(loop):\n    await loop.subprocess_exec(P, 'tool')"),
        ("relance/web/search.py", "import subprocess\nsubprocess.run(['wacli', 'send', n, t])"),
        (
            "relance/extraction/runner.py",
            "async def f():\n    await asyncio.create_subprocess_exec('wacli', 'send', 'x')",
        ),
        ("relance/deploy.py", "os.execv('/usr/bin/matrix-commander', ['-m', 'x'])"),
    ],
)
def test_an_introduced_send_is_caught(path: str, source: str) -> None:
    assert problems(path, source)


def test_reading_matrix_events_is_still_possible() -> None:
    reader = (
        "async def sync(client):\n"
        "    async with client.stream('GET', '/_matrix/client/v3/sync') as response:\n"
        "        return await response.aread()\n"
    )
    reader += "PATHS = ['/_matrix/client/v3/joined_rooms', '/_matrix/client/v3/rooms/x/state']\n"
    assert problems("relance/ingest/matrix_reader.py", reader) == []
