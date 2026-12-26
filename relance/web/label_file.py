"""The labelled evaluation set on disk. Nothing here can write outside data/eval/."""

import fcntl
import json
import os
import posixpath
import secrets
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

from relance.json_wire import decode_wire

DIRECTORY = ("data", "eval")
NAME = "labelled.jsonl"
MAX_BYTES = 16 * 1024 * 1024
MOUNTS = Path("/proc/self/mountinfo")
FLAGS = os.O_NOFOLLOW | os.O_CLOEXEC
Record = dict[str, object]


class LabelFileError(RuntimeError):
    """The labelled set cannot be safely read or written."""


@dataclass(frozen=True)
class Line:
    """One line of the set, kept byte for byte so that removing others never rewrites it."""

    raw: bytes = field(repr=False)
    record: Record | None = field(repr=False)  # None: the line is not a JSON object.

    @classmethod
    def parse(cls, raw: bytes) -> "Line":
        try:
            record = decode_wire(raw)
        except (ValueError, RecursionError):
            record = None
        return cls(raw, record if isinstance(record, dict) else None)

    @classmethod
    def of(cls, record: Record) -> "Line":
        return cls(json.dumps(record, sort_keys=True, allow_nan=False).encode("utf-8"), record)


def _mounts_the_checkouts_data(table: str, data: str, anchor: str) -> bool:
    """Whether what is mounted at `data` is the directory called data beside the anchor's source.

    Both mounts were resolved by the container engine, so a link at data shows as another source.
    Anything that is not clearly the checkout's own directory is refused.
    """
    mounts: dict[str, tuple[str, str]] = {}
    for line in table.splitlines():
        # ID, parent, device, path of the source in its filesystem, mount point. A later line
        # covers an earlier one at the same point. Both paths are escaped alike.
        _, _, device, source, point, *_ = line.split(" ")
        mounts[point] = (device, source)
    if data not in mounts or anchor not in mounts:
        return False
    device, source = mounts[anchor]
    # An editor or git that replaced the anchor file leaves the mounted one marked as deleted.
    checkout = posixpath.dirname(source.removesuffix("//deleted"))
    return mounts[data] == (device, posixpath.join(checkout, DIRECTORY[0]))


class LabelDirectory:
    """File access relative to one locked directory descriptor, with fixed names only."""

    def __init__(self, descriptor: int) -> None:
        self._descriptor = descriptor

    def read(self) -> list[Line]:
        """Every line, damaged or not and at any size, so that stale copies can be dropped."""
        try:
            handle = os.open(NAME, os.O_RDONLY | os.O_NONBLOCK | FLAGS, dir_fd=self._descriptor)
        except FileNotFoundError:
            return []
        with os.fdopen(handle, "rb") as source:
            if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
                raise LabelFileError("The labelled set is not a regular file")
            content = source.read()
        return [Line.parse(raw) for raw in content.splitlines() if raw.strip()]

    def write(self, lines: list[Line]) -> None:
        """Replace the file atomically. A link in its place is replaced, never followed."""
        content = b"".join(line.raw + b"\n" for line in lines)
        temporary = f".{NAME}.{secrets.token_hex(8)}"
        handle = os.open(
            temporary,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | FLAGS,
            0o600,
            dir_fd=self._descriptor,
        )
        try:
            with os.fdopen(handle, "wb") as target:
                target.write(content)
                target.flush()
                os.fsync(target.fileno())
            os.rename(temporary, NAME, src_dir_fd=self._descriptor, dst_dir_fd=self._descriptor)
        except BaseException:
            os.unlink(temporary, dir_fd=self._descriptor)
            raise
        os.fsync(self._descriptor)

    def remove_leftovers(self) -> None:
        """A write killed before its rename leaves message text behind. Call under the lock."""
        for name in os.listdir(self._descriptor):
            if name.startswith(f".{NAME}."):
                os.unlink(name, dir_fd=self._descriptor)


class LabelFile:
    """`root` is the checkout; data/ and data/eval/ below it must be real directories.

    In a container, `anchor` is where a file from the top of the checkout is mounted. A link at
    data/ is followed before the container starts, so only comparing the two mounts can show it.
    """

    def __init__(self, root: Path, anchor: Path | None = None, mounts: Path = MOUNTS) -> None:
        self._root = root
        self._anchor = anchor
        self._mounts = mounts

    def _open(self) -> int:
        # Before anything is made, read or removed.
        if self._anchor is not None and not _mounts_the_checkouts_data(
            self._mounts.read_text(), str(self._root / DIRECTORY[0]), str(self._anchor)
        ):
            raise LabelFileError("The mounted data directory is not the checkout's own")
        descriptor = os.open(self._root, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
        try:
            for part in DIRECTORY:
                flags = os.O_RDONLY | os.O_DIRECTORY | FLAGS
                try:
                    child = os.open(part, flags, dir_fd=descriptor)
                except FileNotFoundError:
                    try:
                        os.mkdir(part, 0o700, dir_fd=descriptor)
                    except FileExistsError:
                        pass
                    child = os.open(part, flags, dir_fd=descriptor)
                os.close(descriptor)
                descriptor = child
        except BaseException:
            os.close(descriptor)
            raise
        return descriptor

    @contextmanager
    def locked(self) -> Iterator[LabelDirectory]:
        """Serialize every read-modify-write across threads and processes."""
        try:
            descriptor = self._open()
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX)
                directory = LabelDirectory(descriptor)
                directory.remove_leftovers()
                yield directory
            finally:
                os.close(descriptor)
        except OSError:
            # The message of an OSError carries a local path.
            raise LabelFileError("The labelled set directory is unavailable or unsafe") from None
