"""Invariant 1: a gateway can send on a GET, so every read over HTTP is listed here.

`test_no_other_channel_send.py` treats GET as reading. This adds what that leaves open: a new
GET, HEAD or OPTIONS request, or a new target for one, fails until it is added to `READS`. A request
is recognised by `request` or `stream` naming such a method, or by a `get`, `head` or `options` on
something that holds a client, with arguments only a request takes, or with a target holding a
slash. A client is known by its name, by a library type on a parameter, field or return, or by
being made by the library, and stays known when it is stored under another name in the same module.
A target held in a variable is listed by the variable's name, not by its value. This guards against
a send path being added by change or by mistake. It does not follow a client with no such type into
another function or module, and it cannot stop code written to hide from it.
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


def paired(target: ast.AST, value: ast.AST) -> Iterator[tuple[ast.AST, ast.AST]]:
    """Each name an assignment stores into, with the expression it takes."""
    if not isinstance(target, ast.Tuple | ast.List):
        yield target, value
        return
    values = value.elts if isinstance(value, ast.Tuple | ast.List) else []
    for position, part in enumerate(target.elts):
        yield from paired(part, values[position] if len(values) == len(target.elts) else value)


def stored(node: ast.AST) -> Iterator[tuple[ast.AST, ast.AST]]:
    """What this node stores where, however it is written."""
    if isinstance(node, ast.Assign):
        for target in node.targets:
            yield from paired(target, node.value)
    elif isinstance(node, ast.AnnAssign | ast.NamedExpr) and node.value is not None:
        yield from paired(node.target, node.value)
    elif isinstance(node, ast.withitem) and node.optional_vars is not None:
        yield from paired(node.optional_vars, node.context_expr)
    elif isinstance(node, ast.For | ast.AsyncFor | ast.comprehension):
        yield from paired(node.target, node.iter)
    elif isinstance(node, ast.arguments):
        positional = [*node.posonlyargs, *node.args]
        defaults = [None] * (len(positional) - len(node.defaults)) + node.defaults
        for arg, default in zip(
            positional + node.kwonlyargs, defaults + node.kw_defaults, strict=True
        ):
            if default is not None:
                yield ast.Name(arg.arg), default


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

    def from_library(value: ast.AST) -> bool:
        return any(isinstance(part, ast.Name) and part.id in libraries for part in ast.walk(value))

    def typed(annotation: ast.AST | None) -> bool:
        """Whether an annotation names a library type, quoted or not."""
        if annotation is None:
            return False
        quoted = [
            ast.parse(part.value, mode="eval")
            for part in ast.walk(annotation)
            if isinstance(part, ast.Constant)
            and isinstance(part.value, str)
            and part.value.partition(".")[0] in libraries
        ]
        return any(from_library(part) for part in [annotation, *quoted])

    def holds(value: ast.AST) -> bool:
        """Whether this expression can be a client, or make one."""
        if isinstance(value, ast.Name | ast.Attribute):
            return last_name(value) in bound
        if isinstance(value, ast.Call):
            return from_library(value) or last_name(value) in bound
        if isinstance(value, ast.Await | ast.NamedExpr | ast.Subscript | ast.Starred):
            return holds(value.value)
        if isinstance(value, ast.BoolOp):
            return any(holds(part) for part in value.values)
        if isinstance(value, ast.IfExp):
            return holds(value.body) or holds(value.orelse)
        if isinstance(value, ast.Tuple | ast.List):
            return any(holds(part) for part in value.elts)
        return False

    def named(target: ast.AST) -> str:
        return last_name(target.value if isinstance(target, ast.Subscript) else target)

    for node in ast.walk(tree):
        if isinstance(node, ast.arg) and typed(node.annotation):
            bound.add(node.arg)
        elif isinstance(node, ast.AnnAssign) and typed(node.annotation):
            bound.add(named(node.target))
        elif isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) and typed(node.returns):
            bound.add(node.name)
        elif isinstance(node, ast.ClassDef) and any(from_library(base) for base in node.bases):
            bound.add(node.name)
    # Stored under another name, it is still a client: follow until no new name turns up.
    stores = [pair for node in ast.walk(tree) for pair in stored(node)]
    while more := {named(target) for target, value in stores if holds(value)} - bound - {""}:
        bound.update(more)

    def client(receiver: ast.AST) -> bool:
        return (
            root_name(receiver) in libraries
            or holds(receiver)
            or bool(CLIENT.search(named(receiver)))
        )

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
        (
            "import httpx2\n"
            "class N:\n"
            "    def __init__(self, gateway: httpx2.AsyncClient):\n"
            "        self._gateway = gateway\n"
            "    def f(self, url):\n"
            "        self._gateway.get(url)"
        ),
        (
            "import httpx2\n"
            "class G:\n"
            "    peer: httpx2.AsyncClient\n"
            "    def f(self, url):\n"
            "        self.peer.get(url)"
        ),
        (
            "import httpx2\n"
            "class N:\n"
            "    def __init__(self, client: httpx2.AsyncClient):\n"
            "        self._gateway = client\n"
            "    def f(self, url):\n"
            "        self._gateway.get(url)"
        ),
        "import httpx2\ndef f(client: httpx2.Client, url):\n    g = client\n    g.get(url)",
        (
            "import httpx2\n"
            "def f(self, c, url):\n"
            "    self.peer = c or httpx2.Client()\n"
            "    self.peer.get(url)"
        ),
        (
            "import httpx2\n"
            "def f(client: httpx2.Client, url):\n"
            "    a = client\n"
            "    b = a\n"
            "    b.get(url)"
        ),
        "import httpx2\ndef f(gateway: 'httpx2.Client', url):\n    gateway.get(url)",
        (
            "import httpx2\n"
            "def make() -> httpx2.Client: ...\n"
            "def f(url):\n"
            "    g = make()\n"
            "    g.get(url)"
        ),
        (
            "import httpx2\n"
            "def f(client: httpx2.Client, url):\n"
            "    with client as g:\n"
            "        g.get(url)"
        ),
        (
            "import httpx2\n"
            "def f(client: httpx2.Client, other, url):\n"
            "    g, h = client, other\n"
            "    g.get(url)"
        ),
        (
            "import httpx2\n"
            "def f(peers: list[httpx2.Client], url):\n"
            "    for peer in peers:\n"
            "        peer.get(url)"
        ),
        "import httpx2\ndef f(peers: dict[str, httpx2.Client], url):\n    peers['a'].get(url)",
        (
            "import httpx2\n"
            "def f(client: httpx2.Client, url):\n"
            "    def g(peer=client):\n"
            "        peer.get(url)"
        ),
        (
            "import httpx2\n"
            "class Gateway(httpx2.Client): ...\n"
            "def f(url):\n"
            "    g = Gateway()\n"
            "    g.get(url)"
        ),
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
