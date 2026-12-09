#!/usr/bin/env python3
# noqa: EXE001

from __future__ import annotations

import argparse
import hashlib
import json
import os
import string
import subprocess
import sys
from collections.abc import Iterator, Sequence
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from agentic_sandbox.consts import (
    APP_NAME,
    DEFAULT_STOP_POLL_INTERVAL_SECONDS,
    DEFAULT_STOP_TIMEOUT_SECONDS,
    HOST_BIND_MOUNTS,
    MAX_MACHINE_NAME_LENGTH,
)

from .backend import recorded_strict, strip_separator
from .mkosi_backend import (
    GUEST_STRICT_CONFIG_MOUNT,
    GUEST_WORK_MOUNT,
    MkosiBackend,
)
from .mounts import DirectoryMount, parse_mounts, recorded_mounts
from .podman_backend import GUI_RUNTIME_DIR, PodmanBackend


class AgenticSandboxError(RuntimeError):
    pass


UNSAFE_SYSTEM_TREES = (
    Path("/boot"),
    Path("/dev"),
    Path("/etc"),
    Path("/proc"),
    Path("/sys"),
    Path("/usr"),
)
UNSAFE_SYSTEM_DIRS = (
    Path("/bin"),
    Path("/lib"),
    Path("/lib64"),
    Path("/root"),
    Path("/run"),
    Path("/sbin"),
    Path("/var"),
)


@dataclass(frozen=True)
class Paths:
    repo_root: Path
    template_dir: Path
    home: Path
    data_dir: Path
    state_dir: Path
    image_dir: Path
    build_marker: Path
    podman_template_dir: Path
    podman_image_dir: Path
    podman_build_marker: Path

    @classmethod
    def detect(cls) -> Paths:
        package_root = Path(__file__).resolve().parent
        repo_root = package_root.parent
        home = Path(os.environ.get("HOME", "~")).expanduser().resolve()
        data_home = Path(
            os.environ.get("XDG_DATA_HOME", home / ".local" / "share")
        ).expanduser()
        state_home = Path(
            os.environ.get("XDG_STATE_HOME", home / ".local" / "state")
        ).expanduser()
        data_dir = data_home / APP_NAME
        state_dir = state_home / APP_NAME
        image_dir = data_dir / "base-image"
        return cls(
            repo_root=repo_root,
            template_dir=package_root / "mkosi",
            home=home,
            data_dir=data_dir,
            state_dir=state_dir,
            image_dir=image_dir,
            build_marker=image_dir / ".image-built.json",
            podman_template_dir=package_root / "podman",
            podman_image_dir=data_dir / "podman-image",
            podman_build_marker=(data_dir / "podman-image") / ".image-built.json",
        )


@dataclass(frozen=True)
class SandboxIdentity:
    cwd: Path
    sandbox_id: str
    unit_name: str
    machine_name: str
    state_file: Path


@dataclass(frozen=True)
class SandboxState:
    cwd: str
    sandbox_id: str
    unit_name: str
    machine_name: str
    image_dir: str
    backend: str
    created_at: str
    mounts: list[str] = field(default_factory=list)
    strict: bool = False


# Compatibility alias for older callers and tests that still use the previous name.
AgenticVMError = AgenticSandboxError


class AgenticSandbox:
    def __init__(
        self,
        paths: Paths,
        cwd: Path,
        backend=None,
        runner=None,
        sleeper=None,
        status_stream=None,
        spinner_enabled: bool | None = None,
        spinner_frame_interval_seconds=None,
    ):
        self.paths = paths
        self.cwd = cwd.resolve()
        self.backend = backend or make_backend(
            "mkosi",
            paths,
            runner=runner,
            sleeper=sleeper,
            status_stream=status_stream,
            spinner_enabled=spinner_enabled,
            spinner_frame_interval_seconds=spinner_frame_interval_seconds,
            error_type=AgenticSandboxError,
        )
        self.backend_name = getattr(self.backend, "name", "mkosi")

    def identity_for(self, cwd: Path | None = None) -> SandboxIdentity:
        resolved = (cwd or self.cwd).resolve()
        digest = hashlib.sha256(str(resolved).encode("utf-8")).hexdigest()[:12]
        machine_name = self.machine_name_for(resolved, digest)
        state_name = (
            f"{digest}.json"
            if self.backend_name == "mkosi"
            else f"{self.backend_name}-{digest}.json"
        )
        return SandboxIdentity(
            cwd=resolved,
            sandbox_id=digest,
            unit_name=f"{machine_name}.service",
            machine_name=machine_name,
            state_file=self.paths.state_dir / state_name,
        )

    def machine_name_for(self, cwd: Path, digest: str) -> str:
        prefix = f"{APP_NAME}-"
        suffix = f"-{digest}"
        max_slug_length = MAX_MACHINE_NAME_LENGTH - len(prefix) - len(suffix)
        encoded_path = self.encode_path_for_name(cwd)
        if len(encoded_path) > max_slug_length:
            encoded_path = encoded_path[:max_slug_length]
        return f"{prefix}{encoded_path}{suffix}"

    def encode_path_for_name(self, path: Path) -> str:
        safe_chars = set(string.ascii_lowercase + string.digits)
        encoded_parts: list[str] = []
        for part in path.parts:
            if part in (path.root, path.anchor):
                continue
            encoded = []
            for char in part.lower():
                if char in safe_chars:
                    encoded.append(char)
                else:
                    encoded.append(f"_{ord(char):02x}")
            encoded_parts.append("".join(encoded) or "_")
        return "-".join(encoded_parts) or "root"

    def create(
        self,
        wait: bool = True,
        backend_args: Sequence[str] = (),
        quiet: bool = False,
        gui: bool = False,
        kvm: bool = False,
        graphics: bool = False,
        mounts: Sequence[str] = (),
        allow_unsafe_cwd: bool = False,
        strict: bool = False,
    ) -> None:
        if backend_args and backend_args[0] != "--":
            raise AgenticSandboxError(
                f"unexpected argument {backend_args[0]!r}; pass backend options after --"
            )
        forwarded_backend_args = strip_separator(backend_args)
        if gui and self.backend_name != "podman":
            raise AgenticSandboxError("--gui is only supported by the podman backend")
        if kvm and self.backend_name != "podman":
            raise AgenticSandboxError("--kvm is only supported by the podman backend")
        if graphics and self.backend_name != "podman":
            raise AgenticSandboxError("--graphics is only supported by the podman backend")
        identity = self.identity_for()
        if not allow_unsafe_cwd and not (
            identity.state_file.exists()
            and (
                self.backend.is_running(identity)
                or (self.backend_name == "podman" and self.backend.is_known(identity))
            )
        ):
            self.validate_cwd()
        reserved_targets = [
            self.cwd,
            *(Path("/root") / relative for relative in HOST_BIND_MOUNTS),
            *(
                (GUEST_WORK_MOUNT, GUEST_STRICT_CONFIG_MOUNT)
                if self.backend_name == "mkosi"
                else (GUI_RUNTIME_DIR,)
            ),
        ]
        try:
            directory_mounts = parse_mounts(mounts, self.cwd, reserved_targets)
        except ValueError as exc:
            raise AgenticSandboxError(str(exc)) from exc
        self.ensure_directories()
        self.prune_stale_state(identity)
        if self.backend.is_running(identity):
            if forwarded_backend_args:
                raise AgenticSandboxError(
                    f"{self.display_name(identity)} is already {self.active_status_word()}; "
                    "stop and recreate it to apply backend options"
                )
            if directory_mounts:
                self.backend.require_mounts(identity, directory_mounts)
            if gui:
                self.backend.require_gui(identity)
            if kvm:
                self.backend.require_kvm(identity)
            if graphics:
                self.backend.require_graphics(identity)
            if strict:
                self.backend.require_strict(identity)
            if wait:
                self.backend.wait_until_ready(identity)
            self.write_state(identity)
            if not quiet:
                print(
                    f"{self.display_name(identity)} is already {self.active_status_word()}"
                )
            return
        self.backend.create(
            identity,
            identity.cwd,
            wait=False,
            backend_args=backend_args,
            **({"gui": True} if gui else {}),
            **({"kvm": True} if kvm else {}),
            **({"graphics": True} if graphics else {}),
            **({"strict": True} if strict else {}),
            **({"mounts": directory_mounts} if directory_mounts else {}),
        )
        self.write_state(
            identity,
            mounts=directory_mounts or None,
            strict=True if strict else None,
        )
        if wait:
            self.backend.wait_until_ready(identity)
        if not quiet:
            print(f"created {self.display_name(identity)}")

    def run_sandbox(
        self, extra_args: Sequence[str], quiet: bool = False, detached: bool = False
    ) -> int:
        if detached:
            self.validate_detached_command(extra_args)
        self.create(wait=True, quiet=quiet)
        return self.exec_in_sandbox(extra_args, detached=detached)

    def exec_in_sandbox(
        self, extra_args: Sequence[str], detached: bool = False
    ) -> int:
        if detached:
            self.validate_detached_command(extra_args)
        identity = self.identity_for()
        self.prune_stale_state(identity)
        return self.backend.ssh(
            identity, identity.cwd, extra_args, **({"detached": True} if detached else {})
        )

    def validate_cwd(self) -> None:
        reason = self.unsafe_cwd_reason(self.cwd)
        if reason is not None:
            raise AgenticSandboxError(
                f"refusing to create sandbox for {self.cwd} ({reason}); "
                "pass --allow-unsafe-cwd to override"
            )

    def unsafe_cwd_reason(self, cwd: Path) -> str | None:
        if cwd == Path("/"):
            return "the filesystem root"
        home = self.paths.home.resolve()
        if cwd == home:
            return "your home directory"
        if home.is_relative_to(cwd):
            return f"an ancestor of your home directory ({home})"
        if cwd in UNSAFE_SYSTEM_DIRS or any(
            cwd.is_relative_to(path) for path in UNSAFE_SYSTEM_TREES
        ):
            return "a system directory"
        for managed_dir in (
            self.paths.data_dir.resolve(),
            self.paths.state_dir.resolve(),
        ):
            if cwd.is_relative_to(managed_dir) or managed_dir.is_relative_to(cwd):
                return "an agentic-sandbox data or state directory"
        for relative in HOST_BIND_MOUNTS:
            bind_dir = (home / relative).resolve()
            if cwd.is_relative_to(bind_dir) or bind_dir.is_relative_to(cwd):
                return "a host agent config directory"
        return None

    def validate_detached_command(self, extra_args: Sequence[str]) -> None:
        if self.backend_name != "podman":
            raise AgenticSandboxError("--detached is only supported by the podman backend")
        command = extra_args[1:] if extra_args and extra_args[0] == "--" else extra_args
        if not command or not command[0]:
            raise AgenticSandboxError("--detached requires a command")

    def list_running(self) -> None:
        projects = {
            self.display_name(identity): str(identity.cwd)
            for identity in self.recorded_identities()
        }
        running = self.backend.running_names() if projects else set()
        rows = [(name, directory) for name, directory in projects.items() if name in running]
        if not rows:
            print("no managed sandboxes are running")
            return
        rows.sort(key=lambda row: row[1])
        rows.insert(0, ("NAME", "DIRECTORY"))
        width = max(len(name) for name, _ in rows)
        for name, directory in rows:
            print(f"{name:<{width}}  {directory}")

    def stop(
        self,
        all_sandboxes: bool = False,
        force: bool = False,
        timeout_seconds: float = DEFAULT_STOP_TIMEOUT_SECONDS,
        poll_interval_seconds: float = DEFAULT_STOP_POLL_INTERVAL_SECONDS,
    ) -> None:
        if all_sandboxes:
            self.stop_all(
                force=force,
                timeout_seconds=timeout_seconds,
                poll_interval_seconds=poll_interval_seconds,
            )
            return
        identity = self.identity_for()
        unit_exists = self.stop_identity(
            identity,
            force=force,
            timeout_seconds=timeout_seconds,
            poll_interval_seconds=poll_interval_seconds,
        )
        print(
            f"stopped {self.display_name(identity)}"
            if unit_exists
            else f"{self.display_name(identity)} was not running"
        )

    def stop_all(
        self,
        force: bool = False,
        timeout_seconds: float = DEFAULT_STOP_TIMEOUT_SECONDS,
        poll_interval_seconds: float = DEFAULT_STOP_POLL_INTERVAL_SECONDS,
    ) -> None:
        stopped_any = False
        cleanup_error = None
        for identity in self.managed_identities():
            try:
                unit_exists = self.stop_identity(
                    identity,
                    force=force,
                    timeout_seconds=timeout_seconds,
                    poll_interval_seconds=poll_interval_seconds,
                )
            except subprocess.CalledProcessError as exc:
                cleanup_error = exc
                continue
            stopped_any = stopped_any or unit_exists
            print(
                f"stopped {self.display_name(identity)}"
                if unit_exists
                else f"{self.display_name(identity)} was not running"
            )
        if cleanup_error is not None:
            raise cleanup_error
        if not stopped_any:
            print("no managed sandboxes were running")

    def stop_identity(
        self,
        identity: SandboxIdentity,
        force: bool,
        timeout_seconds: float,
        poll_interval_seconds: float,
    ) -> bool:
        unit_exists = self.backend.stop(
            identity,
            force=force,
            timeout_seconds=timeout_seconds,
            poll_interval_seconds=poll_interval_seconds,
        )
        identity.state_file.unlink(missing_ok=True)
        return unit_exists

    def rebuild(self) -> None:
        self.backend.rebuild()
        print("rebuilt shared image")

    def ensure_directories(self) -> None:
        self.paths.state_dir.mkdir(parents=True, exist_ok=True)

    def recorded_identities(self) -> Iterator[SandboxIdentity]:
        for state_file in sorted(self.paths.state_dir.glob("*.json")):
            identity = self.identity_from_state_file(state_file)
            if identity is not None:
                yield identity

    def managed_identities(self) -> list[SandboxIdentity]:
        identities: list[SandboxIdentity] = []
        self.ensure_directories()
        for identity in self.recorded_identities():
            if self.backend.is_known(identity):
                identities.append(identity)
            else:
                identity.state_file.unlink(missing_ok=True)
        return identities

    def identity_from_state_file(self, state_file: Path) -> SandboxIdentity | None:
        try:
            state = json.loads(state_file.read_text(encoding="utf-8"))
            if not isinstance(state, dict):
                return None
            if state.get("backend", "mkosi") != self.backend_name:
                return None
            directory = state["cwd"]
            sandbox_id = state.get("sandbox_id")
            if sandbox_id is None:
                sandbox_id = state["vm_id"]
            unit_name = state["unit_name"]
            machine_name = state["machine_name"]
            fields = (directory, sandbox_id, unit_name, machine_name)
            if not all(isinstance(value, str) and value for value in fields):
                return None
            cwd = Path(directory).resolve()
        except (OSError, ValueError, KeyError, RuntimeError):
            return None
        return SandboxIdentity(
            cwd=cwd,
            sandbox_id=sandbox_id,
            unit_name=unit_name,
            machine_name=machine_name,
            state_file=state_file,
        )

    def prune_stale_state(self, identity: SandboxIdentity) -> None:
        if identity.state_file.exists() and not self.backend.is_running(identity):
            if self.backend_name == "podman" and self.backend.is_known(identity):
                return
            identity.state_file.unlink(missing_ok=True)

    def write_state(
        self,
        identity: SandboxIdentity,
        mounts: Sequence[DirectoryMount] | None = None,
        strict: bool | None = None,
    ) -> None:
        state = SandboxState(
            cwd=str(identity.cwd),
            sandbox_id=identity.sandbox_id,
            unit_name=identity.unit_name,
            machine_name=identity.machine_name,
            image_dir=str(self.backend_image_dir()),
            backend=self.backend_name,
            created_at=datetime.now(timezone.utc).isoformat(),
            mounts=(
                [str(mount) for mount in mounts]
                if mounts is not None
                else recorded_mounts(identity.state_file)
            ),
            strict=(
                strict
                if strict is not None
                else recorded_strict(identity.state_file)
            ),
        )
        identity.state_file.write_text(
            json.dumps(asdict(state), indent=2) + "\n", encoding="utf-8"
        )

    def backend_image_dir(self) -> Path:
        return getattr(self.backend, "image_dir", self.paths.image_dir)

    def display_name(self, identity: SandboxIdentity) -> str:
        if self.backend_name == "podman":
            return identity.machine_name
        return identity.unit_name

    def active_status_word(self) -> str:
        if self.backend_name == "podman":
            return "running"
        return "active"


def make_backend(
    name: str,
    paths: Paths,
    *,
    runner=None,
    sleeper=None,
    status_stream=None,
    spinner_enabled: bool | None = None,
    spinner_frame_interval_seconds=None,
    error_type: type[RuntimeError] = RuntimeError,
):
    kwargs = {
        "runner": runner,
        "sleeper": sleeper,
        "status_stream": status_stream,
        "spinner_enabled": spinner_enabled,
        "spinner_frame_interval_seconds": spinner_frame_interval_seconds
        if spinner_frame_interval_seconds is not None
        else 0.1,
        "error_type": error_type,
    }
    if name == "mkosi":
        return MkosiBackend(paths, **kwargs)
    if name == "podman":
        return PodmanBackend(paths, **kwargs)
    raise ValueError(f"unknown backend: {name}")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog=APP_NAME)
    parser.add_argument(
        "-b",
        "--backend",
        choices=("mkosi", "podman"),
        required=True,
        help="select the runtime backend",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)
    create_parser = subparsers.add_parser(
        "create",
        help="build the shared image if needed and create the sandbox for the current directory",
    )
    create_parser.add_argument(
        "--wait",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="wait for the guest to become reachable before returning (default)",
    )
    create_parser.add_argument(
        "--gui",
        action="store_true",
        help="enable Wayland and X11 applications through XWayland (podman only)",
    )
    create_parser.add_argument(
        "--graphics",
        action="store_true",
        help="enable Mesa hardware rendering and preserve supplementary groups "
        "(podman with crun only)",
    )
    create_parser.add_argument(
        "--kvm",
        action="store_true",
        help="expose /dev/kvm and preserve supplementary groups (podman with crun only)",
    )
    create_parser.add_argument(
        "-q",
        "--quiet",
        action="store_true",
        help="suppress agentic-sandbox status messages and spinners",
    )
    create_parser.add_argument(
        "-m",
        "--mount",
        dest="mounts",
        action="append",
        default=[],
        metavar="HOST[:GUEST]",
        help="mount an additional directory read-write; repeat for multiple mounts "
        "(guest defaults to the absolute host path)",
    )
    create_parser.add_argument(
        "--strict",
        action="store_true",
        help="isolate host agent config directories with ephemeral overlay mounts "
        "(best-effort on mkosi)",
    )
    create_parser.add_argument(
        "--allow-unsafe-cwd",
        action="store_true",
        help="allow creating a sandbox for $HOME, /, system, or config directories",
    )
    create_parser.add_argument(
        "backend_args",
        nargs=argparse.REMAINDER,
        help="options passed to the selected backend after --",
    )
    run_parser = subparsers.add_parser(
        "run",
        help="create the sandbox for the current directory if needed, then execute a command inside it",
    )
    run_parser.add_argument(
        "-q",
        "--quiet",
        action="store_true",
        help="suppress agentic-sandbox status messages and spinners",
    )
    exec_parser = subparsers.add_parser(
        "exec",
        help="execute a command or open a shell in the sandbox for the current directory",
    )
    for command_parser in (run_parser, exec_parser):
        command_parser.add_argument(
            "-d",
            "--detached",
            action="store_true",
            help="run a command in the background without attaching (podman only)",
        )
        command_parser.add_argument("exec_args", nargs=argparse.REMAINDER)
    subparsers.add_parser(
        "list", help="list running managed sandboxes for the selected backend"
    )
    stop_parser = subparsers.add_parser(
        "stop",
        help="stop the sandbox for the current directory",
        description="Stop the sandbox for the current directory. If runtime cleanup "
        "fails, its state is retained so you can retry.",
    )
    stop_parser.add_argument(
        "-f",
        "--force",
        action="store_true",
        help="Force-stop without waiting for a shutdown",
    )
    stop_parser.add_argument(
        "-a",
        "--all",
        action="store_true",
        help="stop all managed agentic sandboxes",
    )
    subparsers.add_parser("rebuild", help="rebuild shared image")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    paths = Paths.detect()
    app = AgenticSandbox(
        paths,
        Path.cwd(),
        backend=make_backend(
            args.backend,
            paths,
            spinner_enabled=False if getattr(args, "quiet", False) else None,
            error_type=AgenticSandboxError,
        ),
    )
    try:
        if args.command == "create":
            app.create(
                wait=args.wait,
                backend_args=args.backend_args,
                quiet=args.quiet,
                gui=args.gui,
                kvm=args.kvm,
                graphics=args.graphics,
                mounts=args.mounts,
                allow_unsafe_cwd=args.allow_unsafe_cwd,
                strict=args.strict,
            )
            return 0
        if args.command == "run":
            return app.run_sandbox(
                args.exec_args, quiet=args.quiet, detached=args.detached
            )
        if args.command == "exec":
            return app.exec_in_sandbox(args.exec_args, detached=args.detached)
        if args.command == "list":
            app.list_running()
            return 0
        if args.command == "stop":
            app.stop(all_sandboxes=args.all, force=args.force)
            return 0
        if args.command == "rebuild":
            app.rebuild()
            return 0
    except AgenticSandboxError as exc:
        print(f"{APP_NAME}: {exc}", file=sys.stderr)
        return 1
    except subprocess.CalledProcessError as exc:
        return exc.returncode or 1
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
