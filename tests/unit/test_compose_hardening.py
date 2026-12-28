"""P5-08: every service of every compose file is hardened, or an exception below says why not.

Compose files are found by name. The overlays listed below are laid over compose.yaml, as they are
run. Any other file is checked on its own, so that it is judged by what it declares, and its
services are named file:service, so that no exception of compose.yaml reaches them. A new service
in a listed file, or a new standalone file, is checked without touching this file. A new overlay or
exception is an edit here.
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
SIGNAL = "compose.signal.yaml"
SIGNAL_CLI = "compose.signal-cli.yaml"
BRIDGE = "compose.bridge.yaml"
EXTRACTION = "compose.extraction.yaml"
LABELLING = "compose.labelling.yaml"
BACKUP = "compose.backup.yaml"
LLM = "compose.llm.yaml"
LLM_GPU = "compose.llm.gpu.yaml"
# The names a build may read when it names no file: Docker takes Dockerfile, Podman either.
BUILD_FILES = ("Containerfile", "containerfile", "Dockerfile", "dockerfile")
OVERLAYS = (BACKUP, BRIDGE, EXTRACTION, LABELLING, LLM, LLM_GPU, SIGNAL, SIGNAL_CLI)
# Overlays that only add to another one.
NEEDS = {LLM_GPU: (LLM,)}
NOT_SEARCHED = {".git", ".venv", "data", "node_modules"}
Document = dict[str, Any]

# Keys a service may use. Anything else (privileged, pid, devices, volumes_from, sysctls and so
# on) is refused until someone has looked at it.
SERVICE_KEYS = frozenset(
    "build cap_add cap_drop command cpus depends_on entrypoint env_file environment healthcheck "
    "image mem_limit network_mode networks pids_limit ports profiles read_only restart "
    "security_opt tmpfs user volumes".split()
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
BACKUP_DIR = "${RELANCE_BACKUP_DIR:?provide the backup directory}"
INITIALIZE_WRITES = "first-start setup writes this secret, or hands the directory over"
# A mount is (service, source, target), so that an exception allows that source and no other. The
# first of each value is the overlay the exception belongs to: it does not hold without that file.
WRITABLE_MOUNTS = {
    ("postgres", "pgdata", "/var/lib/postgresql/data"): (BASE, "the database itself"),
    ("migrate", "field", "/run/relance/field"): (BASE, "the field key is created here once"),
    ("fake-signal", "signal-socket", "/run/fake-signal"): (BASE, "the simulator's socket"),
    ("signal-cli", "signal-account", "/state"): (SIGNAL_CLI, "the linked account and its keys"),
    ("signal-cli", "signal-socket", "/run/signal"): (SIGNAL_CLI, "signal-cli's socket"),
    ("signal-link", "signal-account", "/state"): (SIGNAL_CLI, "linking writes the account"),
    ("llm-pull", "llm-models", "/models"): (LLM, "the downloaded model; nothing else is mounted"),
    ("vault", "notes", "/run/relance/vault"): (BASE, "the notes the vault writes and removes"),
    ("web", "./data", "/app/data"): (
        LABELLING,
        "the eval set the owner labels; the parent is mounted so a linked data/eval stays a link",
    ),
    ("backup", BACKUP_DIR, "/run/relance/backups"): (BACKUP, "the encrypted backups"),
    ("initialize", "signal-socket", "/run/relance/socket"): (BASE, INITIALIZE_WRITES),
    ("initialize", "notes", "/run/relance/vault"): (BASE, INITIALIZE_WRITES),
    **{
        ("initialize", name, f"/run/relance/{name}"): (BASE, INITIALIZE_WRITES)
        for name in (
            "gateway-ingest gateway-self gateway-send gateway-discovery ingest-read web-password "
            "web-db ingest-db worker-db relay-db vault-db backup-db"
        ).split()
    },
}
# Files on the host that Compose reads settings from: (service, file), with a reason as above.
ENV_FILES = {
    ("web", "./data/labelling.env"): (
        LABELLING,
        "empty; its absence stops Compose before it creates the target of a dangling link at data",
    ),
}
HOST_PATHS = {
    (
        "gateway",
        "${RELANCE_LIVE_SOCKET_DIR:?provide the live Signal socket directory}",
        "/run/relance/socket",
    ): (SIGNAL, "the live signal-cli socket, which runs on the host"),
    (
        "ingest",
        "${RELANCE_MATRIX_TOKEN_PATH:?provide the access token file}",
        "/run/relance/matrix-token",
    ): (BRIDGE, "the owner's access token"),
    ("web", "./data", "/app/data"): (LABELLING, "the eval set stays in the checkout"),
    ("web", "./compose.labelling.yaml", "/run/relance/labelling-anchor"): (
        LABELLING,
        "read only, to show from inside that data is the checkout's own directory",
    ),
    ("backup", BACKUP_DIR, "/run/relance/backups"): (
        BACKUP,
        "outside the volumes, so that removing the stack or its disk leaves the backups",
    ),
    ("recovery", BACKUP_DIR, "/run/relance/backups"): (BACKUP, "the backups, read only"),
}
OUTBOUND = {
    ("gateway", "alerts"): (BASE, "the optional content-free ntfy ping leaves from the gateway"),
    ("web", "frontend"): (BASE, "a published port needs a network that is not internal"),
    ("ingest", "matrix"): (BRIDGE, "the owner's homeserver"),
    ("signal-cli", "signal-out"): (SIGNAL_CLI, "Signal's servers"),
    ("signal-link", "signal-out"): (SIGNAL_CLI, "Signal's servers"),
    ("llm-pull", "model-download"): (LLM, "downloads the model; it is given no data and no secret"),
}
# A service in another's network has that network's routes and no others.
SHARED_NETWORKS = {
    ("llm", "service:worker"): (LLM, "the worker reaches the model on loopback; neither gets out"),
}
# A root filesystem that must be writable: (service, device that needs it).
WRITABLE_ROOT = {("llm", "nvidia.com/gpu=all"): (LLM_GPU, "NVIDIA's hook writes links into it")}
# Host devices: (service, device).
DEVICES = {("llm", "nvidia.com/gpu=all"): (LLM_GPU, "the GPU that runs the model")}
# In memory, so writable under a read-only root.
TEMPORARY = "/tmp"  # noqa: S108 - the path inside a container, read from a compose file
TMPFS = {
    "postgres": [TEMPORARY, "/run/postgresql"],  # it creates its socket in the second
    "signal-cli": [f"{TEMPORARY}:exec"],  # it loads its native library from there
    "signal-link": [f"{TEMPORARY}:exec"],
}
# The only published port: the web UI, on loopback.
PUBLISHED = {"web": ["127.0.0.1:${RELANCE_PORT:-8000}:8000"]}


def allowed(
    exceptions: Mapping[Any, tuple[str, str]], key: object, layers: tuple[str, ...]
) -> bool:
    return key in exceptions and exceptions[key][0] in (BASE, *layers)


def compose_files(root: Path = ROOT) -> list[str]:
    found = []
    for folder, folders, files in root.walk():
        folders[:] = [name for name in folders if name not in NOT_SEARCHED]
        for name in files:
            if any(fnmatch(name, f"*compose*.{suffix}") for suffix in ("yml", "yaml")):
                found.append((folder / name).relative_to(root).as_posix())
    return sorted(found)


def load(name: str, root: Path = ROOT) -> Document:
    document = yaml.safe_load((root / name).read_text())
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
    source, target, *options = re.split(r":(?![^{}]*\})", str(mount))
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


def configurations(root: Path = ROOT) -> dict[str, tuple[Document, tuple[str, ...], Path]]:
    """Each configuration with the overlays in it and the folder its paths start from."""
    base = load(BASE, root)
    result: dict[str, tuple[Document, tuple[str, ...], Path]] = {BASE: (base, (), root)}
    everything = base
    for name in compose_files(root):
        if name in OVERLAYS:
            overlay = load(name, root)
            layers = (*NEEDS.get(name, ()), name)
            document = base
            for layer in layers:
                document = merge(document, load(layer, root))
            result[name] = (document, layers, root)
            everything = merge(everything, overlay)
        elif name != BASE:
            document = load(name, root)
            services = {f"{name}:{key}": value for key, value in document["services"].items()}
            folder = (root / name).parent
            result[name] = ({**document, "services": services}, (), folder)
    result["all files"] = (everything, OVERLAYS, root)
    return result


def unpinned_bases(containerfile: str) -> list[str]:
    stages: set[str] = set()
    # A syntax line names an image that is pulled to read the file.
    syntax = re.findall(r"(?im)^#\s*syntax\s*=\s*(\S+)", containerfile)
    unpinned = [image for image in syntax if not is_pinned(image)]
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


def image_problems(service: Mapping[str, Any], folder: Path) -> Iterator[str]:
    image = service.get("image", "")
    if "build" not in service:
        if not is_pinned(image):
            yield "image is not pinned to a digest"
        return
    if image and not image.startswith("localhost/"):
        yield "a built image must be named under localhost/"
    build = service["build"]
    build = {"context": build} if isinstance(build, str) else build
    if set(build) - {"context", "dockerfile"}:
        yield "unchecked build setting"
        return
    context = folder / build.get("context", ".")
    names = [build["dockerfile"]] if "dockerfile" in build else BUILD_FILES
    paths = [context / name for name in names if (context / name).is_file()]
    if not paths:
        yield "has no build file to check"
    elif any(unpinned_bases(path.read_text()) for path in paths):
        yield "built from an image that is not pinned to a digest"


def service_problems(
    name: str, service: Mapping[str, Any], folder: Path, layers: tuple[str, ...]
) -> Iterator[str]:
    for key in sorted(set(service) - SERVICE_KEYS - {"devices"}):
        yield f"unchecked setting {key}"
    user = str(service.get("user", ""))
    if name in ROOT_USER:
        if user != "0:0":
            yield "is listed as running as root but does not"
    elif not re.fullmatch(r"[1-9]\d*:[1-9]\d*", user):
        yield "does not set a non-root user and group"
    needed = any(
        allowed(WRITABLE_ROOT, (name, device), layers) for device in service.get("devices", [])
    )
    if service.get("read_only") is not True and not needed:
        yield "root filesystem is writable"
    if service.get("cap_drop") != ["ALL"]:
        yield "does not drop all capabilities"
    if set(service.get("cap_add", [])) != ADDED_CAPABILITIES.get(name, frozenset()):
        yield "added capabilities differ from the listed ones"
    tmpfs = service.get("tmpfs", [])
    if not set([tmpfs] if isinstance(tmpfs, str) else tmpfs) <= set(TMPFS.get(name, [TEMPORARY])):
        yield "has a tmpfs that is not listed"
    if service.get("security_opt") != ["no-new-privileges:true"]:
        yield "security_opt is not exactly no-new-privileges"
    for key in ("mem_limit", "cpus", "pids_limit"):
        if not is_limit(service.get(key, "")):
            yield f"has no {key}"
    yield from image_problems(service, folder)
    devices = service.get("devices", [])
    if any(not allowed(DEVICES, (name, device), layers) for device in devices):
        yield "is given a device that is not listed"
    if service.get("ports", []) != PUBLISHED.get(name, []):
        yield "published ports differ from the listed ones"


def mount_problems(
    name: str, service: Mapping[str, Any], volumes: Document, layers: tuple[str, ...]
) -> Iterator[str]:
    for mount in service.get("volumes", []):
        source, target, read_only = split_mount(mount)
        key = (name, source, target)
        if not read_only and not allowed(WRITABLE_MOUNTS, key, layers):
            yield f"writable mount {target}"
        if source not in volumes and not allowed(HOST_PATHS, key, layers):
            yield f"mounts a host path at {target}"
    # The one string form only: a list or a mapping is refused.
    if "env_file" in service and not allowed(ENV_FILES, (name, str(service["env_file"])), layers):
        yield "reads settings from a host file"


def network_problems(
    name: str, service: Mapping[str, Any], networks: Document, layers: tuple[str, ...]
) -> Iterator[str]:
    if "network_mode" in service:
        mode = service["network_mode"]
        shared = allowed(SHARED_NETWORKS, (name, str(mode)), layers)
        if (mode != "none" and not shared) or "networks" in service:
            yield "network_mode is not none"
        return
    # Without either, or with an empty list or mapping, Compose joins the default network, which
    # reaches the internet.
    for network in service.get("networks") or ["default"]:
        internal = (networks.get(network) or {}).get("internal") is True
        if not internal and not allowed(OUTBOUND, (name, network), layers):
            yield f"joins {network}, which is not internal"


def problems(document: Document, layers: tuple[str, ...] = (), folder: Path = ROOT) -> list[str]:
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
    # podman finds a volume by the start of its name, so podman-compose takes `vault` for
    # `vault-db`, creates it without the project label, and `down -v` leaves it on disk.
    found += [
        f"volume {name}: its name starts the name of volume {other}"
        for name in volumes
        for other in volumes
        if other != name and other.startswith(name)
    ]
    for name, service in document["services"].items():
        reasons = [
            *service_problems(name, service, folder, layers),
            *mount_problems(name, service, volumes, layers),
            *network_problems(name, service, networks, layers),
        ]
        found += [f"{name}: {reason}" for reason in reasons]
    return found


@pytest.mark.parametrize(
    ("removal", "project"),
    [("podman compose down -v", "relance"), ("relance down -v", "relance-live")],
)
def test_a_documented_full_removal_also_removes_the_old_notes_volume(
    removal: str, project: str
) -> None:
    # A stack upgraded without moving its notes keeps the unlabelled `vault` volume, and
    # `down -v` leaves it. Unguarded, `volume rm` of an absent name can remove `vault-db`.
    text = (ROOT / "docs" / "HUMAN_STEPS.md").read_text()
    _, found, after = text.partition(f"\n{removal}\n")
    assert found
    section = "\n" + after.split("\n## ")[0]
    guarded = f"podman volume exists {project}_vault && podman volume rm {project}_vault"
    assert f"\n{guarded}\n" in section


def test_the_search_finds_every_compose_file() -> None:
    top = {path.name for path in ROOT.glob("*compose*.y*ml")}
    assert {BASE, *OVERLAYS} <= top <= set(compose_files())


def test_the_search_finds_files_added_anywhere(tmp_path: Path) -> None:
    (tmp_path / "ops").mkdir()
    (tmp_path / "data").mkdir()
    for name in ("compose.backup.yaml", "ops/docker-compose.yml", "data/compose.yaml"):
        (tmp_path / name).write_text("services: {}\n")
    assert compose_files(tmp_path) == ["compose.backup.yaml", "ops/docker-compose.yml"]


@pytest.mark.parametrize("name", sorted(configurations()))
def test_every_service_is_hardened(name: str) -> None:
    assert problems(*configurations()[name]) == []


def test_every_exception_is_still_needed() -> None:
    found = configurations()
    services = found["all files"][0]["services"]
    assert set(ROOT_USER) | set(ADDED_CAPABILITIES) | set(PUBLISHED) | set(TMPFS) <= set(services)
    for key, (layer, _) in WRITABLE_MOUNTS.items():
        document = found[layer][0]
        mounts = document["services"][key[0]]["volumes"]
        assert (*key[1:], False) in map(split_mount, mounts), key
    for key, (layer, _) in HOST_PATHS.items():
        document = found[layer][0]
        mounts = document["services"][key[0]]["volumes"]
        assert key[1:] in [split_mount(mount)[:2] for mount in mounts], key
        assert key[1] not in document["volumes"]
    for (name, file), (layer, _) in ENV_FILES.items():
        assert found[layer][0]["services"][name]["env_file"] == file
    for (name, network), (layer, _) in OUTBOUND.items():
        document = found[layer][0]
        assert network in document["services"][name]["networks"]
        assert (document["networks"][network] or {}).get("internal") is not True


@pytest.mark.parametrize(
    "file,service",
    [
        # A service named like one of compose.yaml's inherits nothing from it.
        ("compose.restore.yaml", "postgres"),
        # Nor do the root and network exceptions reach it.
        ("ops/compose.restore.yaml", "migrate"),
    ],
)
def test_a_standalone_file_is_checked_alone(tmp_path: Path, file: str, service: str) -> None:
    hardened = load(BASE)["services"][service]
    (tmp_path / "ops").mkdir()
    bare = {"services": {service: {"image": hardened["image"]}}}
    (tmp_path / BASE).write_text("services: {}\n")
    (tmp_path / file).write_text(yaml.safe_dump(bare))
    found = problems(*configurations(tmp_path)[file])
    assert f"{file}:{service}: root filesystem is writable" in found
    assert f"{file}:{service}: does not set a non-root user and group" in found


@pytest.mark.parametrize(
    "service,mount",
    [
        ("gateway", "/:/run/relance/socket:ro"),
        ("ingest", "/:/run/relance/matrix-token:ro"),
        ("web", "/var/run/docker.sock:/app/data"),
        ("web", "pgdata:/app/data"),
        ("vault", "field:/run/relance/vault"),
    ],
)
def test_an_exception_allows_only_its_own_source(service: str, mount: str) -> None:
    document, layers, _ = configurations()["all files"]
    document = copy.deepcopy(document)
    mounts = document["services"][service].get("volumes", [])
    kept = [other for other in mounts if target_of(other) != target_of(mount)]
    document["services"][service]["volumes"] = [*kept, mount]
    assert any(problem.startswith(f"{service}: ") for problem in problems(document, layers))


def test_an_overlay_exception_does_not_hold_without_the_overlay() -> None:
    exceptions = (
        WRITABLE_MOUNTS,
        HOST_PATHS,
        OUTBOUND,
        SHARED_NETWORKS,
        DEVICES,
        WRITABLE_ROOT,
    )
    excepted = {layer for table in exceptions for layer, _ in table.values()} - {BASE}
    for name in OVERLAYS:
        document, layers, _ = configurations()[name]
        assert layers == (*NEEDS.get(name, ()), name)
        assert bool(problems(document)) is (name in excepted), name
    live = configurations()[SIGNAL][0]
    assert problems(live) == ["gateway: mounts a host path at /run/relance/socket"]


def test_the_linking_file_is_complete_on_its_own() -> None:
    """Linking runs it alone, and Docker refuses a service it cannot build or pull."""
    for name, service in load(SIGNAL_CLI, ROOT)["services"].items():
        assert "image" in service, name
        assert service["tmpfs"] == ["/tmp:exec"], name  # signal-cli loads a library from it


def removals(document: Document) -> Iterator[tuple[str, Document]]:
    """Every copy of the document that lacks exactly one hardening setting."""

    def changed() -> tuple[Document, Document]:
        clone = copy.deepcopy(document)
        return clone, clone["services"]

    for name, service in document["services"].items():
        keys = ["read_only", "cap_drop", "security_opt", "mem_limit", "cpus", "pids_limit"]
        # A root service without its user line falls back to the image's non-root user.
        keys += ["user", "network_mode"]
        if any((name, device) in WRITABLE_ROOT for device in service.get("devices", [])):
            keys.remove("read_only")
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
    document, layers, _ = configurations()["all files"]
    cases = dict(removals(document))
    assert len(cases) > 8 * len(document["services"])
    assert [case for case, broken in cases.items() if not problems(broken, layers)] == []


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
        {"volumes": [{"type": "bind", "source": "notes", "target": "/v", "read_only": True}]},
        {"networks": ["frontend"]},
        {"env_file": "./data/labelling.env"},
        {"env_file": [{"path": ".env"}]},
        {"tmpfs": [TEMPORARY, "/app"]},
        {"tmpfs": "/app"},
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
        {"networks": []},
        {"networks": {}},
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
    document["volumes"]["notes"] = {"driver_opts": {"device": "/", "o": "bind"}}
    document["networks"]["database"]["driver"] = "host"
    document["include"] = ["elsewhere.yaml"]
    assert len(problems(document)) == 3


@pytest.mark.parametrize("layer", [BASE, "all files"])
def test_a_volume_name_that_starts_another_is_caught(layer: str) -> None:
    document, layers, _ = configurations()[layer]
    document = copy.deepcopy(document)
    document["volumes"]["vault"] = {}
    assert problems(document, layers) == [
        "volume vault: its name starts the name of volume vault-db"
    ]


def test_an_unpinned_base_image_is_caught() -> None:
    pinned = "docker.io/library/python@sha256:" + "a" * 64
    good = f"FROM {pinned} AS build\nFROM {pinned}\nCOPY --from=build /a /a\n"
    assert unpinned_bases(good) == []
    assert unpinned_bases("FROM python:3.12-slim\n") == ["python:3.12-slim"]
    assert unpinned_bases(good + "COPY --from=alpine:3 /b /b\n") == ["alpine:3"]
    assert unpinned_bases(good + "RUN --mount=type=bind,from=alpine:3 ls\n") == ["alpine:3"]


@pytest.mark.parametrize(
    "build,files",
    [
        # Compose resolves the context from the folder of the file that declares it.
        (".", {"ops/Containerfile": "FROM alpine:latest\n"}),
        ({"context": ".", "dockerfile": "Backup"}, {"ops/Backup": "FROM alpine:latest\n"}),
        # With no dockerfile named, Docker builds Dockerfile even beside a pinned Containerfile.
        (".", {"ops/Containerfile": "FROM {pinned}\n", "ops/Dockerfile": "FROM alpine:latest\n"}),
        # The syntax line pulls the image that reads the build file.
        (".", {"ops/Dockerfile": "# syntax=docker/dockerfile:1\nFROM {pinned}\n"}),
        (".", {}),
    ],
)
def test_the_build_file_compose_reads_is_checked(
    tmp_path: Path, build: object, files: dict[str, str]
) -> None:
    hardened = load(BASE)["services"]["worker"]
    service = {key: value for key, value in hardened.items() if key not in {"networks", "volumes"}}
    service |= {"build": build, "network_mode": "none"}
    (tmp_path / "ops").mkdir()
    (tmp_path / BASE).write_text("services: {}\n")
    (tmp_path / "ops/compose.backup.yaml").write_text(
        yaml.safe_dump({"services": {"backup": service}})
    )
    pinned = "docker.io/library/python@sha256:" + "a" * 64
    for name, text in files.items():
        (tmp_path / name).write_text(text.format(pinned=pinned))
    found = problems(*configurations(tmp_path)["ops/compose.backup.yaml"])
    reasons = ("built from an image that is not pinned to a digest", "has no build file to check")
    assert found in ([f"ops/compose.backup.yaml:backup: {reason}"] for reason in reasons), found
