"""Bounds that keep a database call from waiting forever."""

from typing import Final, TypedDict


class ConnectionLimits(TypedDict):
    connect_timeout: int
    options: str
    tcp_user_timeout: int
    keepalives_idle: int
    keepalives_interval: int
    keepalives_count: int


# The server enforces statement_timeout, so only the TCP settings end a wait on a vanished peer.
LIMITS: Final[ConnectionLimits] = {
    "connect_timeout": 3,
    "options": "-c statement_timeout=5000",
    "tcp_user_timeout": 5000,
    "keepalives_idle": 5,
    "keepalives_interval": 2,
    "keepalives_count": 2,
}
