from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
import time
from abc import ABC, abstractmethod
from collections.abc import Iterator, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import TextIO

from agentic_sandbox.consts import HOST_BIND_MOUNTS

from .mounts import DirectoryMount, recorded_mounts
from .spinner import DEFAULT_SPINNER_FRAME_INTERVAL_SECONDS, Spinner


def template_files(template_dir: Path) -> Iterator[Path]:
    for directory, subdirs, files in os.walk(template_dir, followlinks=True):
        subdirs.sort()
        for name in sorted(files):
            yield Path(directory) / name


def strip_separator(args: Sequence[str]) -> list[str]:
    if args and args[0] == "--":
        return list(args[1:])
    return list(args)


def shell_exec_command(cwd: Path, args: Sequence[str], prefix: str = "") -> str:
    remote_cwd = shlex.quote(str(cwd))
    if not args:
        return f"{prefix}cd {remote_cwd} && exec ${{SHELL:-/bin/bash}} -l"
    remote_command = " ".join(shlex.quote(arg) for arg in args)
    return f"{prefix}cd {remote_cwd} && exec {remote_command}"


def write_text_if_changed(target: Path, content: str, force: bool = False) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    if force or not target.exists() or target.read_text(encoding="utf-8") != content:
        target.write_text(content, encoding="utf-8")


def recorded_strict(state_file: Path) -> bool:
    try:
        state = json.loads(state_file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return isinstance(state, dict) and state.get("strict") is True


class Backend(ABC):
    name = "backend"
    error_type: type[RuntimeError] = RuntimeError
    image_dir: Path
    template_dir: Path
    build_marker: Path

    def __init__(
        self,
        paths,
        runner=None,
        sleeper=None,
        status_stream: TextIO | None = None,
        spinner_enabled: bool | None = None,
        spinner_frame_interval_seconds: float = DEFAULT_SPINNER_FRAME_INTERVAL_SECONDS,
        error_type: type[RuntimeError] = RuntimeError,
    ):
        self.paths = paths
        self.runner = runner or subprocess.run
        self.sleeper = sleeper or time.sleep
        self.status_stream = status_stream or sys.stderr
        self.spinner_enabled = (
            spinner_enabled
            if spinner_enabled is not None
            else hasattr(self.status_stream, "isatty") and self.status_stream.isatty()
        )
        self.spinner_frame_interval_seconds = spinner_frame_interval_seconds
        self.error_type = error_type
        self.init_paths(paths)

    def init_paths(self, paths) -> None:
        self.image_dir = paths.image_dir
        self.template_dir = paths.template_dir
        self.build_marker = paths.build_marker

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

    def ensure_image_dir(self) -> None:
        self.image_dir.mkdir(parents=True, exist_ok=True)

    def ensure_workspace(self, force: bool = False) -> None:
        for source in template_files(self.template_dir):
            relative = source.relative_to(self.template_dir)
            if relative.suffix == ".symlink":
                relative = relative.with_suffix("")
                symlink_target = source.read_text(encoding="utf-8").strip()
                target = self.image_dir / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                if (
                    force
                    or not target.is_symlink()
                    or target.readlink() != Path(symlink_target)
                ):
                    target.unlink(missing_ok=True)
                    target.symlink_to(symlink_target)
                continue
            if relative.suffix == ".in":
                relative = relative.with_suffix("")
                content = self.render_template(source)
            else:
                content = source.read_text(encoding="utf-8")
            target = self.image_dir / relative
            write_text_if_changed(target, content, force=force)
            source_mode = source.stat().st_mode & 0o777
            if target.stat().st_mode & 0o777 != source_mode:
                target.chmod(source_mode)
        self.sync_host_mirrorlist(force=force)

    def render_template(self, source: Path) -> str:
        return source.read_text(encoding="utf-8")

    def sync_host_mirrorlist(self, force: bool = False) -> None:
        return None

    def bind_mount_args(
        self,
        flag: str,
        cwd: Path,
        work_target: Path,
        mounts: Sequence[DirectoryMount] = (),
        *,
        host_bind_root: Path = Path("/root"),
        host_bind_suffix: str = "",
        require_dir: bool = False,
    ) -> list[str]:
        args = [flag, f"{cwd}:{work_target}"]
        for relative in HOST_BIND_MOUNTS:
            source = self.paths.home / relative
            if source.is_dir() if require_dir else source.exists():
                args.extend(
                    [
                        flag,
                        f"{source}:{host_bind_root / relative}{host_bind_suffix}",
                    ]
                )
        for mount in mounts:
            args.extend([flag, str(mount)])
        return args

    def wait_for_probe(
        self,
        identity,
        probe_command: Sequence[str],
        *,
        spinner_message: str,
        inactive_message: str,
        timeout_message: str,
        timeout_seconds: float,
        poll_interval_seconds: float,
    ) -> None:
        deadline = time.monotonic() + timeout_seconds
        spinner = self.make_spinner(spinner_message)
        try:
            while True:
                if not self.is_running(identity):
                    raise self.error_type(inactive_message)
                result = self.run(
                    probe_command,
                    check=False,
                    capture_output=True,
                    text=True,
                )
                if result.returncode == 0:
                    return
                if time.monotonic() >= deadline:
                    raise self.error_type(timeout_message)
                self.sleeper(poll_interval_seconds)
        finally:
            spinner.finish()

    def marker_matches_version(self, marker_path: Path, version: int) -> bool:
        try:
            marker = json.loads(marker_path.read_text(encoding="utf-8"))
        except (ValueError, OSError):
            return False
        return isinstance(marker, dict) and marker.get("image_version") == version

    def write_marker(self, marker_path: Path, **extra: object) -> None:
        payload = {
            "image_dir": str(self.image_dir),
            **extra,
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
        marker_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")

    def should_allocate_tty(self) -> bool:
        return hasattr(sys.stdin, "isatty") and sys.stdin.isatty()

    def make_spinner(self, message: str) -> Spinner:
        spinner = Spinner(
            self.status_stream,
            message,
            self.spinner_frame_interval_seconds,
        )
        if self.spinner_enabled:
            spinner.start()
        return spinner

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
        strict: bool = False,
    ) -> None:
        raise NotImplementedError

    def require_mounts(self, identity, mounts: Sequence[DirectoryMount]) -> None:
        if {str(mount) for mount in mounts} != set(recorded_mounts(identity.state_file)):
            raise self.error_type(
                f"{identity.machine_name} has different or unrecorded mounts; "
                "stop and recreate it with the requested --mount options "
                "(stopping discards the sandbox's writable layer)"
            )

    def require_strict(self, identity) -> None:
        if not recorded_strict(identity.state_file):
            raise self.error_type(
                f"{identity.machine_name} was created without --strict; "
                "stop and recreate it with create --strict "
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
