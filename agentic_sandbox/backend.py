from __future__ import annotations

import json
import os
from abc import ABC, abstractmethod
from collections.abc import Iterator, Sequence
from pathlib import Path

from .mounts import DirectoryMount, recorded_mounts


def template_files(template_dir: Path) -> Iterator[Path]:
    for directory, subdirs, files in os.walk(template_dir, followlinks=True):
        subdirs.sort()
        for name in sorted(files):
            yield Path(directory) / name


class Backend(ABC):
    name = "backend"
    error_type: type[RuntimeError] = RuntimeError

    def run(self, command: Sequence[str], **kwargs):
        kwargs.setdefault("check", True)
        return self.runner(list(command), **kwargs)

    def list_records(self, command: Sequence[str]) -> list[dict]:
        try:
            result = self.run(command, check=False, capture_output=True)
        except OSError as exc:
            raise self.error_type(f"cannot run {command[0]}: {exc}") from exc
        if result.returncode:
            detail = result.stderr.decode(errors="replace").strip() or f"exit status {result.returncode}"
            raise self.error_type(f"{command[0]} listing failed: {detail}")
        try:
            records = json.loads(result.stdout)
        except ValueError as exc:
            raise self.error_type(f"invalid JSON from {command[0]}: {exc}") from exc
        if not isinstance(records, list) or not all(isinstance(row, dict) for row in records):
            raise self.error_type(f"expected a JSON array of objects from {command[0]}")
        return records

    @abstractmethod
    def running_names(self) -> set[str]:
        raise NotImplementedError

    @abstractmethod
    def create(
        self,
        identity,
        cwd: Path,
        wait: bool = True,
        backend_args: Sequence[str] = (),
        mounts: Sequence[DirectoryMount] = (),
    ) -> None:
        raise NotImplementedError

    def require_mounts(self, identity, mounts: Sequence[DirectoryMount]) -> None:
        if {str(mount) for mount in mounts} != set(recorded_mounts(identity.state_file)):
            raise self.error_type(
                f"{identity.machine_name} has different or unrecorded mounts; "
                "stop and recreate it with the requested --mount options "
                "(stopping discards the sandbox's writable layer)"
            )

    @abstractmethod
    def wait_until_ready(self, identity) -> None:
        raise NotImplementedError

    @abstractmethod
    def ssh(self, identity, cwd: Path, extra_args: Sequence[str]) -> int:
        raise NotImplementedError

    @abstractmethod
    def stop(
        self,
        identity,
        force: bool,
        timeout_seconds: float,
        poll_interval_seconds: float,
    ) -> bool:
        raise NotImplementedError

    @abstractmethod
    def rebuild(self) -> None:
        raise NotImplementedError

    @abstractmethod
    def is_running(self, identity) -> bool:
        raise NotImplementedError

    @abstractmethod
    def is_known(self, identity) -> bool:
        raise NotImplementedError
