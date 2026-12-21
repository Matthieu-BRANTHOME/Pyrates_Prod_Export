"""SSH tunnel to the database server.

MySQL is not reached from the Internet: the export opens an SSH connection to
the server with the user's own SSH configuration and key (the `ssh` command),
forwards a free local port to MySQL on the server, and connects to that port.
"""

from __future__ import annotations

import logging
import socket
import subprocess
import time

log = logging.getLogger(__name__)

START_TIMEOUT_SECONDS = 30


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _port_open(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(1)
        return sock.connect_ex(("127.0.0.1", port)) == 0


class SshTunnel:
    """Forward 127.0.0.1:<local_port> to <remote_host>:<remote_port> on the server.

    ``ssh_host`` is a host name or an alias from ~/.ssh/config. Authentication
    is left to ssh (key, agent); the tunnel never asks for a password.
    """

    def __init__(self, ssh_host: str, remote_host: str, remote_port: int):
        self.ssh_host = ssh_host
        self.remote_host = remote_host
        self.remote_port = remote_port
        self.local_port: int | None = None
        self._process: subprocess.Popen | None = None

    def __enter__(self) -> "SshTunnel":
        self.ensure()
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def ensure(self) -> int:
        """Start the tunnel if it is not running and return the local port."""
        if self._process is not None and self._process.poll() is None:
            return self.local_port
        if self._process is not None:
            log.warning("SSH tunnel to %s stopped; reopening it", self.ssh_host)
        self.local_port = _free_port()
        command = [
            "ssh", "-N",
            "-o", "BatchMode=yes",
            "-o", "ExitOnForwardFailure=yes",
            "-o", "ServerAliveInterval=30",
            "-o", "ServerAliveCountMax=3",
            "-L", f"127.0.0.1:{self.local_port}:{self.remote_host}:{self.remote_port}",
            "--",   # SSH_HOST is never read as an option
            self.ssh_host,
        ]
        self._process = subprocess.Popen(
            command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE
        )
        deadline = time.monotonic() + START_TIMEOUT_SECONDS
        while time.monotonic() < deadline:
            if self._process.poll() is not None:
                error = self._process.stderr.read().decode(errors="replace").strip()
                raise SystemExit(
                    f"Could not open the SSH tunnel to {self.ssh_host}: {error or 'ssh exited'}\n"
                    "Check that `ssh " + self.ssh_host + "` works without a password prompt."
                )
            if _port_open(self.local_port):
                log.info("SSH tunnel open: 127.0.0.1:%d -> %s", self.local_port, self.ssh_host)
                return self.local_port
            time.sleep(0.2)
        self.close()
        raise SystemExit(f"The SSH tunnel to {self.ssh_host} did not open within {START_TIMEOUT_SECONDS} s.")

    def close(self) -> None:
        if self._process is not None and self._process.poll() is None:
            self._process.terminate()
            try:
                self._process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self._process.kill()
        self._process = None
