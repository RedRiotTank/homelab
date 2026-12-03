"""Command runners used by drctl stage and image export."""

from __future__ import annotations

import logging
import shlex
import subprocess
from dataclasses import dataclass
from typing import Protocol


class CommandRunner(Protocol):
    def run(self, argv: list[str], timeout: int = 120) -> subprocess.CompletedProcess:
        ...


class LocalRunner:
    def __init__(self, logger: logging.Logger | None = None):
        self.logger = logger or logging.getLogger("dr-runner")

    def run(self, argv: list[str], timeout: int = 120) -> subprocess.CompletedProcess:
        self.logger.debug("run: %s", " ".join(shlex.quote(part) for part in argv))
        return subprocess.run(
            argv,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout,
            check=False,
        )


@dataclass
class SshTarget:
    host: str
    user: str = "deployer"
    port: int = 22
    identity_file: str = ""
    known_hosts: str = ""

    @property
    def destination(self) -> str:
        return f"{self.user}@{self.host}"


class RemoteRunner:
    """Run shell commands on a host over SSH."""

    def __init__(
        self,
        target: SshTarget,
        *,
        local: LocalRunner | None = None,
        logger: logging.Logger | None = None,
    ):
        self.target = target
        self.local = local or LocalRunner(logger)
        self.logger = logger or logging.getLogger("dr-runner")

    def run(self, argv: list[str], timeout: int = 120) -> subprocess.CompletedProcess:
        command = " ".join(shlex.quote(part) for part in argv)
        ssh = ["ssh", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=accept-new"]
        if self.target.identity_file:
            ssh += ["-i", self.target.identity_file]
        if self.target.known_hosts:
            ssh += ["-o", f"UserKnownHostsFile={self.target.known_hosts}"]
        ssh += ["-p", str(self.target.port), self.target.destination, command]
        return self.local.run(ssh, timeout=timeout)


def run_checked(
    runner: CommandRunner,
    argv: list[str],
    *,
    timeout: int = 120,
    description: str = "",
) -> subprocess.CompletedProcess:
    completed = runner.run(argv, timeout=timeout)
    if completed.returncode != 0:
        detail = completed.stderr.strip() or completed.stdout.strip()
        raise RuntimeError(
            f"{description or 'command'} failed ({completed.returncode}): {detail}"
        )
    return completed
