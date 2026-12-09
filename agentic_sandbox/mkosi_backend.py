from __future__ import annotations

import shlex
from collections.abc import Sequence
from pathlib import Path

from agentic_sandbox.consts import (
    DEFAULT_PACKAGES,
    HOST_BIND_MOUNTS,
    HOST_PACMAN_MIRRORLIST,
)

from .backend import (
    Backend,
    recorded_strict,
    shell_exec_command,
    strip_separator,
    write_text_if_changed,
)
from .mounts import DirectoryMount

DEFAULT_RUNTIME_SIZE = "32G"
DEFAULT_BOOT_TIMEOUT_SECONDS = 60.0
DEFAULT_BOOT_POLL_INTERVAL_SECONDS = 1.0
BASE_IMAGE_VERSION = 1
IMAGE_FILENAME = "image.raw"
HOST_MIRRORLIST_TARGETS = (
    Path("mkosi.sandbox/etc/pacman.d/mirrorlist"),
    Path("mkosi.extra/etc/pacman.d/mirrorlist"),
)
GUEST_WORK_MOUNT = Path("/mnt/work")
GUEST_STRICT_CONFIG_MOUNT = Path("/run/agentic-sandbox-host-config")
GUEST_STRICT_OVERLAY_DIR = Path("/var/tmp/agentic-sandbox-strict")


class MkosiBackend(Backend):
    name = "mkosi"

    def create(
        self,
        identity,
        cwd: Path,
        wait: bool = True,
        backend_args: Sequence[str] = (),
        mounts: Sequence[DirectoryMount] = (),
        strict: bool = False,
    ) -> None:
        self.ensure_image_dir()
        self.ensure_workspace()
        self.ensure_ssh_credentials()
        self.ensure_image_built()
        forwarded = strip_separator(backend_args)
        command = [
            *self.mkosi_cmd(
                "--vmm=qemu",
                "--machine",
                identity.machine_name,
                "--ephemeral=yes",
                "--console=read-only",
                "--runtime-size",
                DEFAULT_RUNTIME_SIZE,
                "--runtime-network=user",
                "--register=no",
                *forwarded,
                "vm",
            ),
            *self.runtime_tree_args(cwd, mounts, strict=strict),
        ]
        self.run(
            [
                "systemd-run",
                "--user",
                "--unit",
                identity.unit_name,
                "--description",
                f"agentic-sandbox sandbox for {identity.cwd}",
                "--collect",
                "--service-type=exec",
                "--working-directory",
                str(self.image_dir),
                *command,
            ]
        )
        if wait:
            self.wait_for_machine(identity)

    def wait_until_ready(self, identity) -> None:
        self.wait_for_machine(identity)

    def ssh(self, identity, cwd: Path, extra_args: Sequence[str]) -> int:
        if not self.is_running(identity):
            raise self.error_type(f"{identity.unit_name} is not active")
        command = self.mkosi_cmd("--machine", identity.machine_name, "ssh")
        command.extend(["--", *self.ssh_remote_args(identity, cwd, extra_args)])
        return self.run(command).returncode

    def stop(
        self,
        identity,
        force: bool,
        timeout_seconds: float,
        poll_interval_seconds: float,
    ) -> bool:
        unit_exists = self.is_known(identity)
        if not unit_exists:
            return False
        if force:
            self.force_stop_unit(identity)
            return True
        self.request_graceful_stop(identity)
        if not self.wait_for_unit_inactive(
            identity,
            timeout_seconds=timeout_seconds,
            poll_interval_seconds=poll_interval_seconds,
        ):
            self.force_stop_unit(identity)
        return True

    def rebuild(self) -> None:
        self.ensure_image_dir()
        self.ensure_workspace(force=True)
        self.ensure_ssh_credentials()
        self.build_image()

    def running_names(self) -> set[str]:
        records = self.list_records([
            "systemctl", "--user", "list-units", "--type=service", "--state=active",
            "--output=json",
        ])
        names: set[str] = set()
        for record in records:
            unit = record.get("unit")
            if not isinstance(unit, str):
                raise self.error_type("expected a unit name from systemctl list-units")
            names.add(unit)
        return names

    def is_running(self, identity) -> bool:
        return self.unit_active_state(identity) == "active"

    def unit_active_state(self, identity) -> str | None:
        result = self.run(
            ["systemctl", "--user", "is-active", identity.unit_name],
            check=False,
            capture_output=True,
            text=True,
        )
        if result.returncode in (0, 3, 4):
            return (result.stdout or "").strip() or None
        return None

    def is_known(self, identity) -> bool:
        result = self.run(
            ["systemctl", "--user", "status", identity.unit_name],
            check=False,
            capture_output=True,
            text=True,
        )
        return result.returncode == 0 or "Loaded:" in (result.stdout or "") + (
            result.stderr or ""
        )

    def runtime_tree_args(
        self,
        cwd: Path,
        mounts: Sequence[DirectoryMount] = (),
        *,
        strict: bool = False,
    ) -> list[str]:
        return self.bind_mount_args(
            "--runtime-tree",
            cwd,
            GUEST_WORK_MOUNT,
            mounts,
            host_bind_root=(
                GUEST_STRICT_CONFIG_MOUNT if strict else Path("/root")
            ),
            require_dir=strict,
        )

    def ssh_remote_args(
        self, identity, cwd: Path, extra_args: Sequence[str]
    ) -> list[str]:
        forwarded = strip_separator(extra_args)
        setup = (
            "export CLAUDE_CONFIG_DIR=/root/.claude && "
            + self.remote_workspace_setup(cwd)
        )
        if recorded_strict(identity.state_file):
            setup += self.remote_strict_config_setup()
        remote_script = shell_exec_command(cwd, forwarded, prefix=setup)
        if not forwarded or self.should_allocate_tty():
            return ["-t", remote_script]
        return [remote_script]

    def remote_strict_config_setup(self) -> str:
        relatives = " ".join(shlex.quote(str(rel)) for rel in HOST_BIND_MOUNTS)
        staged = shlex.quote(str(GUEST_STRICT_CONFIG_MOUNT))
        overlay = shlex.quote(str(GUEST_STRICT_OVERLAY_DIR))
        return (
            f"for rel in {relatives}; do "
            f'lower={staged}/"$rel"; target=/root/"$rel"; '
            'if [ -d "$lower" ] && ! mountpoint -q "$target"; then '
            f'upper={overlay}/upper/"$rel"; work={overlay}/work/"$rel"; '
            'mkdir -p "$target" "$upper" "$work" && '
            'mount -t overlay overlay '
            '-o "lowerdir=$lower,upperdir=$upper,workdir=$work" "$target" || exit 1; '
            "fi; done && "
        )

    def remote_workspace_setup(self, cwd: Path) -> str:
        remote_cwd = shlex.quote(str(cwd))
        guest_work_mount = shlex.quote(str(GUEST_WORK_MOUNT))
        return (
            f"mkdir -p {guest_work_mount} {remote_cwd} && "
            f"if ! mountpoint -q {remote_cwd}; then "
            f"mount --bind {guest_work_mount} {remote_cwd}; "
            f"fi && "
        )

    def sync_host_mirrorlist(self, force: bool = False) -> None:
        if not HOST_PACMAN_MIRRORLIST.exists():
            raise self.error_type(
                f"host pacman mirrorlist is missing: {HOST_PACMAN_MIRRORLIST}"
            )
        content = HOST_PACMAN_MIRRORLIST.read_text(encoding="utf-8")
        for relative in HOST_MIRRORLIST_TARGETS:
            write_text_if_changed(self.image_dir / relative, content, force=force)

    def render_template(self, source: Path) -> str:
        template = source.read_text(encoding="utf-8")
        return template.replace("@PACKAGES@", ",".join(DEFAULT_PACKAGES))

    def ensure_ssh_credentials(self) -> None:
        key = self.image_dir / "mkosi.key"
        crt = self.image_dir / "mkosi.crt"
        if key.exists() and crt.exists():
            return
        self.run(self.mkosi_cmd("genkey"))

    def ensure_image_built(self) -> None:
        if not self.image_is_built():
            self.build_image()

    def image_is_built(self) -> bool:
        return (
            self.marker_matches_version(self.build_marker, BASE_IMAGE_VERSION)
            and (self.image_dir / IMAGE_FILENAME).is_file()
        )

    def build_image(self) -> None:
        self.build_marker.unlink(missing_ok=True)
        self.run(self.mkosi_cmd("-f", "build"))
        self.write_build_marker()

    def wait_for_machine(
        self,
        identity,
        timeout_seconds: float = DEFAULT_BOOT_TIMEOUT_SECONDS,
        poll_interval_seconds: float = DEFAULT_BOOT_POLL_INTERVAL_SECONDS,
    ) -> None:
        self.wait_for_probe(
            identity,
            self.mkosi_cmd("--machine", identity.machine_name, "ssh", "--", "true"),
            spinner_message=f"Waiting for {identity.machine_name} to boot",
            inactive_message=f"{identity.unit_name} is not active",
            timeout_message=(
                f"timed out waiting for {identity.machine_name} to become reachable"
            ),
            timeout_seconds=timeout_seconds,
            poll_interval_seconds=poll_interval_seconds,
        )

    def request_graceful_stop(self, identity) -> None:
        self.run(
            self.mkosi_cmd("--machine", identity.machine_name, "ssh", "--", "poweroff"),
            check=False,
            capture_output=True,
            text=True,
        )

    def wait_for_unit_inactive(
        self,
        identity,
        timeout_seconds: float,
        poll_interval_seconds: float,
    ) -> bool:
        remaining = max(timeout_seconds, 0.0)
        spinner = self.make_spinner(f"Waiting for {identity.machine_name} to power off")
        while True:
            state = self.unit_active_state(identity)
            if state in {"inactive", "failed", "unknown"}:
                spinner.finish()
                return True
            if state is None or remaining <= 0:
                spinner.finish()
                return False
            sleep_duration = min(poll_interval_seconds, remaining)
            self.sleeper(sleep_duration)
            remaining -= sleep_duration

    def force_stop_unit(self, identity) -> None:
        self.run(["systemctl", "--user", "stop", identity.unit_name])
        if self.is_unit_failed(identity.unit_name):
            self.run(
                ["systemctl", "--user", "reset-failed", identity.unit_name],
                check=False,
            )

    def is_unit_failed(self, unit_name: str) -> bool:
        result = self.run(
            ["systemctl", "--user", "is-failed", unit_name],
            check=False,
            capture_output=True,
            text=True,
        )
        return result.returncode == 0 and (result.stdout or "").strip() == "failed"

    def write_build_marker(self) -> None:
        self.write_marker(self.build_marker, image_version=BASE_IMAGE_VERSION)

    def mkosi_cmd(self, *args: str) -> list[str]:
        return ["mkosi", "--directory", str(self.image_dir), *args]
