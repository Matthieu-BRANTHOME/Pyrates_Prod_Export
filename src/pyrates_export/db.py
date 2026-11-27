"""MySQL connection helpers."""

from __future__ import annotations

import contextlib
import logging
import ssl
from dataclasses import replace
from typing import Callable, Iterator

import pymysql
import pymysql.cursors

from pyrates_export.config import DbConfig
from pyrates_export.tunnel import SshTunnel

log = logging.getLogger(__name__)

# Rows without a game id cannot be attributed to a game and are excluded everywhere.
VALID_GAME_FILTER = "`game_id` IS NOT NULL AND `game_id` <> ''"


def connect(cfg: DbConfig, *, streaming: bool = False) -> pymysql.connections.Connection:
    """Open a connection to cfg.host:cfg.port.

    With ``streaming=True`` the cursor is unbuffered (SSCursor): rows are read
    from the socket as they are fetched instead of being loaded in memory.
    """
    conn = pymysql.connect(
        host=cfg.host,
        port=cfg.port,
        user=cfg.user,
        password=cfg.password,
        database=cfg.database,
        charset="utf8mb4",
        cursorclass=pymysql.cursors.SSCursor if streaming else pymysql.cursors.Cursor,
        connect_timeout=30,
        read_timeout=cfg.read_timeout,
        write_timeout=60,
        ssl=ssl.create_default_context() if cfg.ssl else None,
    )
    if streaming:
        # Keep the server from dropping the connection while we are busy
        # writing a chunk to disk. Not all hosts allow changing it.
        try:
            with conn.cursor() as cur:
                cur.execute("SET SESSION net_write_timeout = 3600")
        except pymysql.MySQLError as exc:
            log.debug("Could not raise net_write_timeout: %s", exc)
    return conn


@contextlib.contextmanager
def connector(cfg: DbConfig, *, streaming: bool = False) -> Iterator[Callable[[], object]]:
    """Yield a function that opens a new connection, through SSH if configured.

    The tunnel, if any, stays open for the whole block and is reopened if it
    drops, so retries after a lost connection go through a working tunnel.
    """
    if not cfg.ssh_host:
        yield lambda: connect(cfg, streaming=streaming)
        return
    with SshTunnel(cfg.ssh_host, cfg.host, cfg.port) as tunnel:

        def open_connection():
            port = tunnel.ensure()
            return connect(replace(cfg, host="127.0.0.1", port=port), streaming=streaming)

        yield open_connection
