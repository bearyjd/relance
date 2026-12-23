"""Invariant 1: a gateway can send on a GET, so every read over HTTP is listed here.

`test_no_other_channel_send.py` treats GET as reading. This adds what that leaves open: a new
GET, HEAD or OPTIONS request, or a new target for one, fails until it is added to `READS`. A request
is recognised by `request` or `stream` naming such a method, or by a `get`, `head` or `options` on
something that holds a client, with arguments only a request takes, or with a target holding a
slash. A target held in a variable is listed by the variable's name, not by its value. This guards
against a send path being added by change or by mistake. It cannot stop code written to hide from
it.
"""

import ast
import re
from collections.abc import Iterator
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
CODE = ("relance", "tools", "scripts")

# Every read the tree makes over HTTP, by the expression that names its target.
READS = {
    "relance/extraction/reader.py": {"path"},  # The ingest service's private API.
    "relance/ingest/matrix.py": {"path"},  # Its request hook allows three read paths only.
    "relance/ingest/pull.py": {"'/events/ingest'"},
    "relance/relay/service.py": {"'/events/self'"},
    "relance/web/browser.py": {"'/conversations'"},
}

LIBRARIES = {"aiohttp", "http.client", "httpcore", "httpx", "httpx2", "requests", "urllib3"}
SHORTHAND = {"get", "head", "options"}
BY_METHOD = {"request", "stream", "build_request"}
METHODS = {"GET", "HEAD", "OPTIONS"}
# What a client is usually called.
CLIENT = re.compile("client|session|http", re.IGNORECASE)
REQUEST_ONLY = {"auth", "cookies", "follow_redirects", "headers", "params", "timeout"}


def rendered(node: ast.AST) -> str:
    """A string as it would be built, with `x` for each part known only when it runs."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        return "".join(rendered(value) for value in node.values)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return rendered(node.left) + rendered(node.right)
    return "x"


def last_name(node: ast.AST) -> str:
    if isinstance(node, ast.Call):
        node = node.func
    return getattr(node, "attr", getattr(node, "id", ""))


def root_name(node: ast.AST) -> str:
    while isinstance(node, ast.Attribute | ast.Call):
        node = node.func if isinstance(node, ast.Call) else node.value
    return getattr(node, "id", "")


def reads(source: str) -> set[str]:
    """The target of every read this module could make over HTTP."""
    tree = ast.parse(source)
    found: set[str] = set()
    libraries: set[str] = set()
    # Names that hold a client, whatever they are called.
    bound: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            libraries |= {
                alias.asname or alias.name.partition(".")[0]
                for alias in node.names
                if alias.name in LIBRARIES
            }
        elif isinstance(node, ast.ImportFrom) and node.module in LIBRARIES:
            libraries |= {alias.asname or alias.name for alias in node.names}
            found |= {f"imports {a.name}" for a in node.names if a.name in SHORTHAND | BY_METHOD}
    # A route declaration serves a request and makes none.
    decorators = {
        id(part)
        for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef)
        for decorator in node.decorator_list
        for part in (decorator, getattr(decorator, "func", decorator))
    }
    calls = {id(node.func): node for node in ast.walk(tree) if isinstance(node, ast.Call)}

    def from_library(value: ast.AST | None) -> bool:
        return value is not None and any(
            isinstance(part, ast.Name) and part.id in libraries for part in ast.walk(value)
        )

    for node in ast.walk(tree):
        if isinstance(node, ast.arg) and from_library(node.annotation):
            bound.add(node.arg)
        elif isinstance(node, ast.withitem) and from_library(node.context_expr):
            bound.add(last_name(node.optional_vars) if node.optional_vars else "")
        elif isinstance(node, ast.Assign | ast.AnnAssign | ast.NamedExpr):
            if from_library(node.value) and isinstance(node.value, ast.Call):
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                bound.update(last_name(target) for target in targets)
    bound.discard("")

    def client(receiver: ast.AST) -> bool:
        name = last_name(receiver)
        return root_name(receiver) in libraries or name in bound or bool(CLIENT.search(name))

    for node in ast.walk(tree):
        if id(node) in decorators:
            continue
        if isinstance(node, ast.Call) and last_name(node) == "getattr" and len(node.args) > 1:
            name = rendered(node.args[1])
            if name in SHORTHAND and client(node.args[0]):
                found.add(f"looks up {name}")
        if isinstance(node, ast.Call) and last_name(node) == "methodcaller":
            if [rendered(a) for a in node.args[:1]] in [[n] for n in SHORTHAND]:
                if any("/" in rendered(argument) for argument in node.args[1:]):
                    found.add("looks up a read")
        if not isinstance(node, ast.Attribute) or not isinstance(node.ctx, ast.Load):
            continue
        call = calls.get(id(node))
        keywords = {word.arg: word.value for word in call.keywords} if call else {}
        if node.attr in SHORTHAND:
            target = (
                [*call.args[:1], *([keywords["url"]] if "url" in keywords else [])] if call else []
            )
            if not (
                client(node.value)
                or REQUEST_ONLY & set(keywords)
                or any("/" in rendered(value) for value in target[:1])
            ):
                continue
            if call is None:
                found.add(f"passes on {node.attr}")
            else:
                found.add(ast.unparse(target[0]) if target else "no target")
        elif node.attr in BY_METHOD and call is not None:
            method = [*call.args[:1], *([keywords["method"]] if "method" in keywords else [])]
            # A method known only when it runs is the other check's to refuse.
            if method and rendered(method[0]).upper() in METHODS:
                target = [*call.args[1:2], *([keywords["url"]] if "url" in keywords else [])]
                found.add(ast.unparse(target[0]) if target else "no target")
    return found


def shipped() -> Iterator[tuple[str, str]]:
    for folder in CODE:
        for path in sorted((ROOT / folder).rglob("*.py")):
            yield path.relative_to(ROOT).as_posix(), path.read_text(encoding="utf-8")


def test_every_read_over_http_is_listed() -> None:
    found = {path: targets for path, text in shipped() if (targets := reads(text))}
    unlisted = {path: targets - READS.get(path, set()) for path, targets in found.items()}
    assert {path: targets for path, targets in unlisted.items() if targets} == {}
    # A check that no longer sees the reads there are would pass on anything.
    assert set(READS) <= set(found)


@pytest.mark.parametrize(
    "source",
    [
        "def f(client, text):\n    client.get('/send', params={'text': text})",
        "def f(u):\n    httpx2.get(u)",
        "import httpx2 as web\ndef f(u):\n    web.get(u)",
        "import httpx2\ndef f(u):\n    httpx2.Client().head(u)",
        "def f(self, u):\n    self._client.options(u)",
        "def f(c, t):\n    c.get(f'https://gateway.example.test/send?text={t}')",
        "def f(c, base):\n    c.get(base + '/send')",
        "def f(c, u, t):\n    c.get(u, params={'text': t})",
        "def f(c, u):\n    c.get(url=u, headers={})",
        "def f(c):\n    c.stream('GET', '/send')",
        "def f(c):\n    c.request('get', '/send')",
        "def f(c):\n    c.request(method='GET', url='/send')",
        "def f(c):\n    c.build_request('GET', '/send')",
        "async def f(u):\n    await asyncio.to_thread(httpx2.get, u)\nimport httpx2",
        "def f(client, u):\n    partial(client.get, u)()",
        "def f(client, u):\n    getattr(client, 'get')(u)",
        "def f(c):\n    methodcaller('get', '/send')(c)",
        "from httpx2 import get",
        "import httpx2\ndef f(gateway: httpx2.AsyncClient, u):\n    gateway.get(u)",
        "import httpx2\ndef f(u):\n    with httpx2.Client() as gateway:\n        gateway.get(u)",
        "import httpx2\ndef f(self, u):\n    self.peer = httpx2.Client()\n    self.peer.get(u)",
        "from httpx2 import Client as C\ndef f(u):\n    C().get(u)",
    ],
)
def test_a_send_on_get_is_caught(source: str) -> None:
    assert reads(source)
    # A module that may read one thing may not read another.
    assert reads(source) - READS["relance/web/browser.py"]


@pytest.mark.parametrize(
    "source",
    [
        "def f(row):\n    return row.get('text')",
        "def f(request):\n    return request.cookies.get('session', '')",
        "@app.get('/healthz')\ndef health():\n    return {}",
        "def f(c):\n    c.stream('POST', '/x')",
    ],
)
def test_what_is_not_a_read_over_http_is_left_alone(source: str) -> None:
    assert reads(source) == set()
