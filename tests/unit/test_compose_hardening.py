"""P5-08: every service of every compose file is hardened, or an exception below says why not.

Compose files are found by name and each one is laid over compose.yaml, as it is run, so a new
service or a new overlay is checked without touching this file. A new exception is an edit here,
with its reason.
"""

import copy
import re
from collections.abc import Iterator, Mapping
from fnmatch import fnmatch
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
BASE = "compose.yaml"
NOT_SEARCHED = {".git", ".venv", "data", "node_modules"}
Document = dict[str, Any]

# Keys a service may use. Anything else (privileged, pid, devices, volumes_from, sysctls and so
# on) is refused until someone has looked at it.
SERVICE_KEYS = frozenset(
    "build cap_add cap_drop command cpus depends_on entrypoint environment healthcheck image "
    "mem_limit network_mode networks pids_limit ports profiles read_only restart security_opt "
    "tmpfs user volumes".split()
)

# Exceptions, each with its reason.
ROOT_USER = {
    "initialize": "new volumes belong to root, and it hands them to the application user. "
    "It has no network.",
    "migrate": "it creates the field key in a root-owned volume and reads the 0400 database "
    "passwords. It reaches only the database network.",
}
ADDED_CAPABILITIES = {
    # CHOWN hands files over, DAC_OVERRIDE reads them again on a later start, and FOWNER is
    # needed to change and hard link a file that already belongs to the application user.
    "initialize": frozenset({"CHOWN", "DAC_OVERRIDE", "FOWNER"}),
    "migrate": frozenset({"CHOWN", "DAC_OVERRIDE", "FOWNER"}),
}
INITIALIZE_WRITES = "first-start setup writes this secret, or hands the directory over"
WRITABLE_MOUNTS = {
    ("postgres", "/var/lib/postgresql/data"): "the database itself",
    ("migrate", "/run/relance/field"): "the field key is created here once",
    ("fake-signal", "/run/fake-signal"): "the simulator creates its socket here",
    ("vault", "/run/relance/vault"): "the notes the vault service writes and removes",
    ("web", "/app/data/eval"): "labelling overlay only: the eval set the owner labels",
    **{
        ("initialize", f"/run/relance/{name}"): INITIALIZE_WRITES
        for name in (
            "gateway-ingest gateway-self gateway-send gateway-discovery ingest-read web-password "
            "web-db ingest-db worker-db relay-db vault-db vault socket"
        ).split()
    },
}
HOST_PATHS = {
    ("gateway", "/run/relance/socket"): "the live signal-cli socket, which runs on the host",
    ("ingest", "/run/relance/matrix-token"): "bridge overlay only: the owner's access token",
    ("web", "/app/data/eval"): "labelling overlay only: the eval set stays in the checkout",
}
OUTBOUND = {
    ("gateway", "alerts"): "the optional content-free ntfy ping leaves from the gateway",
    ("web", "frontend"): "a published port needs a network that is not internal",
    ("ingest", "matrix"): "bridge overlay only: the owner's homeserver",
}
# The only published port: the web UI, on loopback.
PUBLISHED = {"web": ["127.0.0.1:${RELANCE_PORT:-8000}:8000"]}


def compose_files(root: Path = ROOT) -> list[str]:
    found = []
    for folder, folders, files in root.walk():
        folders[:] = [name for name in folders if name not in NOT_SEARCHED]
        for name in files:
            if any(fnmatch(name, f"*compose*.{suffix}") for suffix in ("yml", "yaml")):
                found.append((folder / name).relative_to(root).as_posix())
    return sorted(found)


def load(name: str) -> Document:
    document = yaml.safe_load((ROOT / name).read_text())
    assert isinstance(document, dict), name
    return document


def target_of(mount: object) -> str:
    return split_mount(mount)[1]


def split_mount(mount: object) -> tuple[str, str, bool]:
    """Source, target and whether it is read only."""
    if isinstance(mount, dict):
        # Only type volume names a volume: a bind's source is a host path even if it matches one.
        source = str(mount.get("source", "")) if mount.get("type") == "volume" else ""
        return source, mount["target"], mount.get("read_only") is True
    # A colon inside ${NAME:-default} does not separate the parts.
    text = re.sub(r"\$\{[^}]*\}", "${}", str(mount))
    source, target, *options = text.split(":")
    return source, target, bool(options) and "ro" in options[0].split(",")


def merge(base: Any, over: Any, key: str = "") -> Any:
    """Lay an overlay over the base the way Compose does, for the keys used here."""
    if key in {"command", "entrypoint", "test"}:
        return over
    if isinstance(base, dict) and isinstance(over, dict):
        merged = dict(base)
        for name, value in over.items():
            merged[name] = merge(base[name], value, name) if name in base else value
        return merged
    if isinstance(base, list) and isinstance(over, list):
        if key == "volumes":
            return list({target_of(mount): mount for mount in base + over}.values())
        return base + [value for value in over if value not in base]
    return over


def configurations() -> dict[str, Document]:
    """The base alone, each other file over it, and all of them together."""
    names = compose_files()
    base = load(BASE)
    result = {BASE: base}
    everything = base
    for name in names:
        if name != BASE:
            result[name] = merge(base, load(name))
            everything = merge(everything, load(name))
    result["all files"] = everything
    return result


def unpinned_bases(containerfile: str) -> list[str]:
    stages: set[str] = set()
    unpinned = []
    for line in containerfile.splitlines():
        words = line.split()
        if not words:
            continue
        if words[0].upper() == "FROM":
            image, *rest = [word for word in words[1:] if not word.startswith("--")]
            sources = [image]
            if len(rest) == 2:
                stages.add(rest[1])
        else:
            # COPY --from=image and RUN --mount=...,from=image pull an image too.
            sources = re.findall(r"(?:--from=|,from=)([^,\s]+)", line)
        unpinned += [s for s in sources if s not in stages and not is_pinned(s)]
    return unpinned


def is_pinned(image: str) -> bool:
    return re.fullmatch(r"[^$\s]+@sha256:[0-9a-f]{64}", image) is not None


def is_limit(value: object) -> bool:
    # Zero and -1 mean no limit. An interpolated value could be set to either.
    match = re.fullmatch(r"(\d+(?:\.\d+)?)[bkmg]?", str(value))
    return match is not None and float(match[1]) > 0


def image_problems(service: Mapping[str, Any]) -> Iterator[str]:
    image = service.get("image", "")
    if "build" not in service:
        if not is_pinned(image):
            yield "image is not pinned to a digest"
        return
    if image and not image.startswith("localhost/"):
        yield "a built image must be named under localhost/"
    build = service["build"]
    build = {"context": build} if isinstance(build, str) else build
    path = ROOT / build.get("context", ".") / build.get("dockerfile", "Containerfile")
    if set(build) - {"context", "dockerfile"}:
        yield "unchecked build setting"
    elif unpinned_bases(path.read_text()):
        yield "built from an image that is not pinned to a digest"


def service_problems(name: str, service: Mapping[str, Any]) -> Iterator[str]:
    for key in sorted(set(service) - SERVICE_KEYS):
        yield f"unchecked setting {key}"
    user = str(service.get("user", ""))
    if name in ROOT_USER:
        if user != "0:0":
            yield "is listed as running as root but does not"
    elif not re.fullmatch(r"[1-9]\d*:[1-9]\d*", user):
        yield "does not set a non-root user and group"
    if service.get("read_only") is not True:
        yield "root filesystem is writable"
    if service.get("cap_drop") != ["ALL"]:
        yield "does not drop all capabilities"
    if set(service.get("cap_add", [])) != ADDED_CAPABILITIES.get(name, frozenset()):
        yield "added capabilities differ from the listed ones"
    if service.get("security_opt") != ["no-new-privileges:true"]:
        yield "security_opt is not exactly no-new-privileges"
    for key in ("mem_limit", "cpus", "pids_limit"):
        if not is_limit(service.get(key, "")):
            yield f"has no {key}"
    yield from image_problems(service)
    if service.get("ports", []) != PUBLISHED.get(name, []):
        yield "published ports differ from the listed ones"
    for mount in service.get("volumes", []):
        _, target, read_only = split_mount(mount)
        if not read_only and (name, target) not in WRITABLE_MOUNTS:
            yield f"writable mount {target}"


def network_problems(name: str, service: Mapping[str, Any], networks: Document) -> Iterator[str]:
    if "network_mode" in service:
        if service["network_mode"] != "none" or "networks" in service:
            yield "network_mode is not none"
        return
    # Without either, Compose joins the default network, which reaches the internet.
    for network in service.get("networks", ["default"]):
        internal = (networks.get(network) or {}).get("internal") is True
        if not internal and (name, network) not in OUTBOUND:
            yield f"joins {network}, which is not internal"


def problems(document: Document) -> list[str]:
    found = []
    for key in sorted(set(document) - {"services", "networks", "volumes"}):
        if not key.startswith("x-"):
            found.append(f"unchecked top-level setting {key}")
    networks = document.get("networks", {})
    for name, network in networks.items():
        if set(network or {}) - {"internal"}:
            found.append(f"network {name}: unchecked setting")
    volumes = document.get("volumes", {})
    # A driver option can turn a named volume into a mount of any host path.
    found += [f"volume {name}: has settings" for name, volume in volumes.items() if volume]
    for name, service in document["services"].items():
        reasons = [*service_problems(name, service), *network_problems(name, service, networks)]
        for mount in service.get("volumes", []):
            source, target, _ = split_mount(mount)
            if source not in volumes and (name, target) not in HOST_PATHS:
                reasons.append(f"mounts a host path at {target}")
        found += [f"{name}: {reason}" for reason in reasons]
    return found


def test_the_search_finds_every_compose_file() -> None:
    top = {path.name for path in ROOT.glob("*compose*.y*ml")}
    assert {BASE, "compose.signal.yaml"} <= top <= set(compose_files())


def test_the_search_finds_files_added_anywhere(tmp_path: Path) -> None:
    (tmp_path / "ops").mkdir()
    (tmp_path / "data").mkdir()
    for name in ("compose.backup.yaml", "ops/docker-compose.yml", "data/compose.yaml"):
        (tmp_path / name).write_text("services: {}\n")
    assert compose_files(tmp_path) == ["compose.backup.yaml", "ops/docker-compose.yml"]


@pytest.mark.parametrize("name", sorted(configurations()))
def test_every_service_is_hardened(name: str) -> None:
    assert problems(configurations()[name]) == []


def test_every_exception_is_still_needed() -> None:
    services = configurations()["all files"]["services"]
    networks = configurations()["all files"]["networks"]
    mounts = {
        (name, target): (source, read_only)
        for name, service in services.items()
        for source, target, read_only in map(split_mount, service.get("volumes", []))
    }
    assert set(ROOT_USER) | set(ADDED_CAPABILITIES) | set(PUBLISHED) <= set(services)
    assert set(WRITABLE_MOUNTS) <= {key for key, (_, read_only) in mounts.items() if not read_only}
    volumes = configurations()["all files"]["volumes"]
    assert set(HOST_PATHS) <= {key for key, (source, _) in mounts.items() if source not in volumes}
    for name, network in OUTBOUND:
        assert network in services[name]["networks"]
        assert (networks[network] or {}).get("internal") is not True


def removals(document: Document) -> Iterator[tuple[str, Document]]:
    """Every copy of the document that lacks exactly one hardening setting."""

    def changed() -> tuple[Document, Document]:
        clone = copy.deepcopy(document)
        return clone, clone["services"]

    for name, service in document["services"].items():
        keys = ["read_only", "cap_drop", "security_opt", "mem_limit", "cpus", "pids_limit"]
        # A root service without its user line falls back to the image's non-root user.
        keys += ["user", "network_mode"]
        for key in [key for key in keys if key in service]:
            clone, services = changed()
            del services[name][key]
            yield f"{name} without {key}", clone
        for index, mount in enumerate(service.get("volumes", [])):
            if split_mount(mount)[2]:
                clone, services = changed()
                services[name]["volumes"][index] = re.sub(r":ro(,[zZ])?$", "", mount)
                yield f"{name} with {target_of(mount)} writable", clone
        for index, port in enumerate(service.get("ports", [])):
            clone, services = changed()
            services[name]["ports"][index] = port.removeprefix("127.0.0.1:")
            yield f"{name} published on every address", clone
        if "@sha256:" in service.get("image", ""):
            clone, services = changed()
            services[name]["image"] = service["image"].partition("@")[0]
            yield f"{name} without a digest", clone
    for network, settings in document["networks"].items():
        if (settings or {}).get("internal"):
            clone, _ = changed()
            del clone["networks"][network]["internal"]
            yield f"network {network} not internal", clone


def test_removing_any_one_setting_is_caught() -> None:
    document = configurations()["all files"]
    cases = dict(removals(document))
    assert len(cases) > 8 * len(document["services"])
    assert [case for case, broken in cases.items() if not problems(broken)] == []


@pytest.mark.parametrize(
    "added",
    [
        {"privileged": True},
        {"pid": "host"},
        {"network_mode": "host"},
        {"cap_add": ["NET_ADMIN"]},
        {"security_opt": ["no-new-privileges:true", "seccomp:unconfined"]},
        {"user": "0:10001"},
        {"user": "${RELANCE_UID:-10001}:10001"},
        {"mem_limit": "${RELANCE_MEMORY:-0}"},
        {"pids_limit": -1},
        {"ports": ["127.0.0.1:9000:9000"]},
        {"volumes": ["/var/run/docker.sock:/var/run/docker.sock:ro"]},
        {"volumes": ["pgdata:/backups"]},
        {"volumes": [{"type": "bind", "source": "vault", "target": "/v", "read_only": True}]},
        {"networks": ["frontend"]},
    ],
)
def test_weakening_a_service_is_caught(added: Document) -> None:
    document = load(BASE)
    service = document["services"]["worker"]
    service.update(added)
    if "network_mode" in added:
        del service["networks"]
    assert any(problem.startswith("worker: ") for problem in problems(document))


@pytest.mark.parametrize(
    "added",
    [
        {"image": "docker.io/library/alpine"},
        {"networks": None},
    ],
)
def test_a_service_added_later_is_checked(added: Document) -> None:
    hardened = load(BASE)["services"]["worker"]
    service = {key: value for key, value in hardened.items() if key not in {"build", "volumes"}}
    service["image"] = "docker.io/library/alpine@sha256:" + "0" * 64
    assert problems(merge(load(BASE), {"services": {"backup": service}})) == []
    service.update(added)
    if added == {"networks": None}:
        del service["networks"]
    assert problems(merge(load(BASE), {"services": {"backup": service}}))


def test_network_and_volume_settings_are_checked() -> None:
    document = load(BASE)
    document["volumes"]["vault"] = {"driver_opts": {"device": "/", "o": "bind"}}
    document["networks"]["database"]["driver"] = "host"
    document["include"] = ["elsewhere.yaml"]
    assert len(problems(document)) == 3


def test_an_unpinned_base_image_is_caught() -> None:
    pinned = "docker.io/library/python@sha256:" + "a" * 64
    good = f"FROM {pinned} AS build\nFROM {pinned}\nCOPY --from=build /a /a\n"
    assert unpinned_bases(good) == []
    assert unpinned_bases("FROM python:3.12-slim\n") == ["python:3.12-slim"]
    assert unpinned_bases(good + "COPY --from=alpine:3 /b /b\n") == ["alpine:3"]
    assert unpinned_bases(good + "RUN --mount=type=bind,from=alpine:3 ls\n") == ["alpine:3"]
