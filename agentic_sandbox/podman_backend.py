from __future__ import annotations

import os
import subprocess
from collections.abc import Sequence
from pathlib import Path

from agentic_sandbox.consts import (
    HOST_PACMAN_MIRRORLIST,
    PODMAN_GUI_PACKAGES,
    PODMAN_PACKAGES,
)

from .backend import (
    Backend,
    shell_exec_command,
    strip_separator,
    write_text_if_changed,
)
from .mounts import DirectoryMount

DEFAULT_BOOT_TIMEOUT_SECONDS = 30.0
DEFAULT_BOOT_POLL_INTERVAL_SECONDS = 1.0
ARCH_LINUX_IMAGE = "docker.io/archlinux:latest"
BASE_IMAGE_VERSION = 1
GUI_LABEL = "io.agentic-sandbox.gui"
GUI_IMAGE_VERSION = 3
GUI_RUNTIME_DIR = Path("/run/agentic-sandbox-gui")
GUI_WAYLAND_DISPLAY = "wayland-0"
GUI_X_DISPLAY = ":0"
KVM_DEVICE = Path("/dev/kvm")
KVM_LABEL = "io.agentic-sandbox.kvm"
GRAPHICS_LABEL = "io.agentic-sandbox.graphics"
STRICT_LABEL = "io.agentic-sandbox.strict"
DRI_DEVICE_DIR = Path("/dev/dri")
DRM_SYSFS_DIR = Path("/sys/class/drm")
NVIDIA_VENDOR_ID = 0x10DE


class PodmanBackend(Backend):
    name = "podman"
    gui_build_marker: Path

    def init_paths(self, paths) -> None:
        self.image_dir = paths.podman_image_dir
        self.template_dir = paths.podman_template_dir
        self.build_marker = paths.podman_build_marker
        self.gui_build_marker = self.image_dir / ".gui-image-built.json"

    def create(
        self,
        identity,
        cwd: Path,
        wait: bool = True,
        backend_args: Sequence[str] = (),
        gui: bool = False,
        kvm: bool = False,
        graphics: bool = False,
        mounts: Sequence[DirectoryMount] = (),
        strict: bool = False,
    ) -> None:
        known = self.is_known(identity)
        if mounts and known:
            self.require_mounts(identity, mounts)
        if gui and known:
            self.require_gui(identity)
        if kvm and known:
            self.require_kvm(identity)
        if graphics and known:
            self.require_graphics(identity)
        if strict and known:
            self.require_strict(identity)
        if strip_separator(backend_args) and known:
            raise self.error_type(
                f"{identity.machine_name} already exists; "
                "stop and recreate it to apply backend options "
                "(stopping removes the container's writable layer)"
            )
        if not known:
            command = self.create_cmd(
                identity,
                cwd,
                backend_args,
                gui=gui,
                kvm=kvm,
                graphics=graphics,
                mounts=mounts,
                strict=strict,
            )
            self.ensure_image_dir()
            self.ensure_workspace()
            self.ensure_image_built(gui=gui, graphics=graphics)
            self.run(command)
        if not self.is_running(identity):
            self.run(["podman", "start", identity.machine_name])
        if wait:
            self.wait_for_container(identity)

    def wait_until_ready(self, identity) -> None:
        self.wait_for_container(identity)

    def ssh(
        self, identity, cwd: Path, extra_args: Sequence[str], *, detached: bool = False
    ) -> int:
        if not self.is_running(identity):
            if not self.is_known(identity):
                raise self.error_type(f"{identity.machine_name} is not running")
            self.run(["podman", "start", identity.machine_name])
            self.wait_for_container(identity)
        elif self.gui_enabled(identity):
            self.wait_for_container(identity)
        return self.run(
            self.exec_cmd(identity, cwd, extra_args, detached=detached)
        ).returncode

    def stop(
        self,
        identity,
        force: bool,
        timeout_seconds: float,
        poll_interval_seconds: float,
    ) -> bool:
        del poll_interval_seconds
        if not self.is_known(identity):
            return False
        if force:
            self.remove_container(identity, force=True)
            return True
        stop_result = self.run(
            [
                "podman",
                "stop",
                "--time",
                str(max(int(timeout_seconds), 0)),
                identity.machine_name,
            ],
            check=False,
            capture_output=True,
            text=True,
        )
        self.remove_container(identity, force=stop_result.returncode != 0)
        return True

    def rebuild(self) -> None:
        self.ensure_image_dir()
        self.ensure_workspace(force=True)
        self.run(["podman", "pull", ARCH_LINUX_IMAGE])
        self.build_image()

    def running_names(self) -> set[str]:
        records = self.list_records(
            ["podman", "ps", "--filter", "status=running", "--format", "json"]
        )
        names: set[str] = set()
        for record in records:
            aliases = record.get("Names")
            if not isinstance(aliases, list) or not all(
                isinstance(name, str) for name in aliases
            ):
                raise self.error_type("expected a Names array of strings from podman ps")
            names.update(aliases)
        return names

    def is_running(self, identity) -> bool:
        result = self.run(
            [
                "podman",
                "container",
                "inspect",
                "--format",
                "{{.State.Running}}",
                identity.machine_name,
            ],
            check=False,
            capture_output=True,
            text=True,
        )
        return result.returncode == 0 and (result.stdout or "").strip() == "true"

    def is_known(self, identity) -> bool:
        result = self.run(
            ["podman", "container", "exists", identity.machine_name],
            check=False,
            capture_output=True,
            text=True,
        )
        return result.returncode == 0

    def create_cmd(
        self,
        identity,
        cwd: Path,
        backend_args: Sequence[str] = (),
        gui: bool = False,
        kvm: bool = False,
        graphics: bool = False,
        mounts: Sequence[DirectoryMount] = (),
        strict: bool = False,
    ) -> list[str]:
        forwarded = strip_separator(backend_args)
        options = self.gui_args() if gui else []
        if kvm:
            options.extend(self.kvm_args())
        if graphics:
            options.extend(self.graphics_args())
        if strict:
            options.extend(["--label", f"{STRICT_LABEL}=enabled"])
        if kvm or graphics:
            options.extend(["--group-add", "keep-groups"])
        entrypoint = (
            [
                "xwayland-satellite",
                GUI_X_DISPLAY,
                "-nolisten",
                "tcp",
            ]
            if gui
            else [
                "/bin/sh",
                "-lc",
                'trap "exit 0" TERM INT; while :; do sleep 3600 & wait $! || :; done',
            ]
        )
        if gui and not graphics:
            entrypoint.append("-shm")
        return [
            "podman",
            "create",
            "--name",
            identity.machine_name,
            "--hostname",
            identity.machine_name,
            "--workdir",
            str(cwd),
            *self.mount_args(cwd, mounts, strict=strict),
            *options,
            *forwarded,
            self.gui_image_tag if gui or graphics else self.image_tag,
            *entrypoint,
        ]

    def gui_args(self) -> list[str]:
        display = Path(os.environ.get("WAYLAND_DISPLAY") or "wayland-0")
        if not display.is_absolute():
            runtime_dir = os.environ.get("XDG_RUNTIME_DIR")
            if not runtime_dir or not Path(runtime_dir).is_absolute():
                raise self.error_type(
                    "--gui requires a Wayland session: set XDG_RUNTIME_DIR "
                    "to an absolute path or WAYLAND_DISPLAY to an absolute socket path"
                )
            display = Path(runtime_dir) / display
        if not display.is_socket():
            raise self.error_type(
                f"Wayland socket does not exist or is not a socket: {display}"
            )
        return [
            "--init",
            "--label",
            f"{GUI_LABEL}=wayland",
            "--tmpfs",
            f"{GUI_RUNTIME_DIR}:rw,mode=0700",
            "--volume",
            f"{display}:{GUI_RUNTIME_DIR / GUI_WAYLAND_DISPLAY}:ro",
            "--env",
            f"XDG_RUNTIME_DIR={GUI_RUNTIME_DIR}",
            "--env",
            f"WAYLAND_DISPLAY={GUI_WAYLAND_DISPLAY}",
            "--env",
            f"DISPLAY={GUI_X_DISPLAY}",
        ]

    def gui_enabled(self, identity) -> bool:
        result = self.run(
            [
                "podman",
                "container",
                "inspect",
                "--format",
                '{{ index .Config.Labels "' + GUI_LABEL + '" }}',
                identity.machine_name,
            ],
            capture_output=True,
            text=True,
        )
        return (result.stdout or "").strip() == "wayland"

    def require_gui(self, identity) -> None:
        if not self.gui_enabled(identity):
            raise self.error_type(
                f"{identity.machine_name} was created without --gui; "
                "stop and recreate it with create --gui "
                "(stopping removes the container's writable layer)"
            )

    def kvm_args(self) -> list[str]:
        try:
            is_device = KVM_DEVICE.is_char_device()
        except OSError as exc:
            raise self.error_type(f"cannot inspect {KVM_DEVICE}: {exc}") from exc
        if not is_device:
            raise self.error_type(
                f"--kvm requires the host character device {KVM_DEVICE}; "
                "check that KVM is enabled on the host"
            )
        if not os.access(KVM_DEVICE, os.R_OK | os.W_OK):
            raise self.error_type(
                f"--kvm requires read/write access to {KVM_DEVICE}; "
                "check the device permissions and your host kvm group membership"
            )
        return [
            "--device",
            f"{KVM_DEVICE}:{KVM_DEVICE}:rw",
            "--label",
            f"{KVM_LABEL}=enabled",
        ]

    def kvm_enabled(self, identity) -> bool:
        result = self.run(
            [
                "podman",
                "container",
                "inspect",
                "--format",
                '{{ index .Config.Labels "' + KVM_LABEL + '" }}',
                identity.machine_name,
            ],
            capture_output=True,
            text=True,
        )
        return (result.stdout or "").strip() == "enabled"

    def require_kvm(self, identity) -> None:
        if not self.kvm_enabled(identity):
            raise self.error_type(
                f"{identity.machine_name} was created without --kvm; "
                "stop and recreate it with create --kvm "
                "(stopping removes the container's writable layer)"
            )

    def graphics_devices(self) -> list[Path]:
        devices = []
        for device in sorted(DRI_DEVICE_DIR.glob("renderD*")):
            if self.uses_nvidia_driver(device):
                continue
            try:
                is_device = device.is_char_device()
            except OSError as exc:
                raise self.error_type(f"cannot inspect {device}: {exc}") from exc
            if not is_device:
                raise self.error_type(
                    f"--graphics requires a host character device at {device}"
                )
            if not os.access(device, os.R_OK | os.W_OK):
                raise self.error_type(
                    f"--graphics requires read/write access to {device}; "
                    "check the device permissions and your host render/video "
                    "group membership"
                )
            devices.append(device)
        if not devices:
            raise self.error_type(
                "--graphics requires a Mesa-compatible GPU render device in "
                f"{DRI_DEVICE_DIR}; "
                "check that a supported graphics driver is loaded on the host "
                "(Nouveau is supported; NVIDIA's own drivers, including nvidia-open, "
                "are not supported)"
            )
        return devices

    def uses_nvidia_driver(self, device: Path) -> bool:
        sysfs_device = DRM_SYSFS_DIR / device.name / "device"
        try:
            try:
                vendor = int((sysfs_device / "vendor").read_text(encoding="utf-8"), 16)
            except FileNotFoundError:
                vendor = None
            try:
                driver = (sysfs_device / "driver").resolve(strict=True).name
            except FileNotFoundError:
                driver = None
        except (OSError, ValueError) as exc:
            raise self.error_type(
                f"cannot identify GPU render device {device} through {sysfs_device}: {exc}"
            ) from exc
        if vendor is None and driver is None:
            raise self.error_type(
                f"cannot identify GPU render device {device}; "
                f"check that vendor or driver information is available in {sysfs_device}"
            )
        return driver == "nvidia" or (vendor == NVIDIA_VENDOR_ID and driver != "nouveau")

    def graphics_args(self) -> list[str]:
        args = []
        for device in self.graphics_devices():
            args.extend(["--device", f"{device}:{device}:rw"])
        args.extend(["--label", f"{GRAPHICS_LABEL}=enabled"])
        return args

    def graphics_enabled(self, identity) -> bool:
        result = self.run(
            [
                "podman",
                "container",
                "inspect",
                "--format",
                '{{ index .Config.Labels "' + GRAPHICS_LABEL + '" }}',
                identity.machine_name,
            ],
            capture_output=True,
            text=True,
        )
        return (result.stdout or "").strip() == "enabled"

    def require_graphics(self, identity) -> None:
        if not self.graphics_enabled(identity):
            raise self.error_type(
                f"{identity.machine_name} was created without --graphics; "
                "stop and recreate it with create --graphics "
                "(stopping removes the container's writable layer)"
            )

    def strict_enabled(self, identity) -> bool:
        result = self.run(
            [
                "podman",
                "container",
                "inspect",
                "--format",
                '{{ index .Config.Labels "' + STRICT_LABEL + '" }}',
                identity.machine_name,
            ],
            capture_output=True,
            text=True,
        )
        return (result.stdout or "").strip() == "enabled"

    def require_strict(self, identity) -> None:
        if not self.strict_enabled(identity):
            raise self.error_type(
                f"{identity.machine_name} was created without --strict; "
                "stop and recreate it with create --strict "
                "(stopping removes the container's writable layer)"
            )

    def exec_cmd(
        self, identity, cwd: Path, extra_args: Sequence[str], *, detached: bool = False
    ) -> list[str]:
        forwarded = strip_separator(extra_args)
        if detached and (not forwarded or not forwarded[0]):
            raise self.error_type("--detached requires a command")
        allocate_tty = not detached and (not forwarded or self.should_allocate_tty())
        command = ["podman", "exec", "--workdir", str(cwd)]
        if allocate_tty:
            term = os.environ.get("TERM")
            if term is not None:
                command.extend(["--env", f"TERM={term}"])
        if detached:
            command.append("--detach")
        else:
            command.append("-i")
            if allocate_tty:
                command.append("-t")
        command.append(identity.machine_name)
        command.extend(["/bin/sh", "-lc", shell_exec_command(cwd, forwarded)])
        return command

    def mount_args(
        self,
        cwd: Path,
        mounts: Sequence[DirectoryMount] = (),
        *,
        strict: bool = False,
    ) -> list[str]:
        return self.bind_mount_args(
            "--volume",
            cwd,
            cwd,
            mounts,
            host_bind_suffix=":O" if strict else "",
            require_dir=strict,
        )

    @property
    def image_tag(self) -> str:
        return "localhost/agentic-sandbox:base"

    @property
    def gui_image_tag(self) -> str:
        return "localhost/agentic-sandbox:gui"

    def build_cmd(self, gui: bool = False) -> list[str]:
        return [
            "podman",
            "build",
            "--no-cache",
            *(["--pull=never"] if gui else []),
            "--tag",
            self.gui_image_tag if gui else self.image_tag,
            "--file",
            str(self.image_dir / ("Containerfile.gui" if gui else "Containerfile")),
            str(self.image_dir),
        ]

    def render_template(self, source: Path) -> str:
        template = source.read_text(encoding="utf-8")
        template = template.replace("@BASE_IMAGE@", self.image_tag)
        template = template.replace("@GUI_PACKAGES@", " ".join(PODMAN_GUI_PACKAGES))
        return template.replace("@PACKAGES@", " \\\n        ".join(PODMAN_PACKAGES))

    def sync_host_mirrorlist(self, force: bool = False) -> None:
        content = ""
        if HOST_PACMAN_MIRRORLIST.exists():
            content = HOST_PACMAN_MIRRORLIST.read_text(encoding="utf-8")
        write_text_if_changed(
            self.image_dir / "host-mirrorlist", content, force=force
        )

    def ensure_image_built(self, gui: bool = False, graphics: bool = False) -> None:
        if not self.image_is_built():
            self.build_image()
        if (gui or graphics) and not self.image_is_built(gui=True):
            self.build_image(gui=True)

    def image_exists(self, tag: str) -> bool:
        result = self.run(
            ["podman", "image", "exists", tag],
            check=False,
            capture_output=True,
            text=True,
        )
        return result.returncode == 0

    def image_is_built(self, gui: bool = False) -> bool:
        marker_path = self.gui_build_marker if gui else self.build_marker
        version = GUI_IMAGE_VERSION if gui else BASE_IMAGE_VERSION
        if not self.marker_matches_version(marker_path, version):
            return False
        return self.image_exists(self.gui_image_tag if gui else self.image_tag)

    def build_image(self, gui: bool = False) -> None:
        marker_path = self.gui_build_marker if gui else self.build_marker
        marker_path.unlink(missing_ok=True)
        if not gui:
            self.gui_build_marker.unlink(missing_ok=True)
        self.run(self.build_cmd(gui=gui))
        self.write_build_marker(gui=gui)

    def wait_for_container(
        self,
        identity,
        timeout_seconds: float = DEFAULT_BOOT_TIMEOUT_SECONDS,
        poll_interval_seconds: float = DEFAULT_BOOT_POLL_INTERVAL_SECONDS,
    ) -> None:
        gui = self.gui_enabled(identity)
        probe = ["timeout", "2", "xdpyinfo"] if gui else ["true"]
        target = "GUI display" if gui else "container"
        self.wait_for_probe(
            identity,
            ["podman", "exec", identity.machine_name, *probe],
            spinner_message=f"Waiting for {identity.machine_name} to start",
            inactive_message=(
                f"{identity.machine_name} is not running; "
                f"check podman logs {identity.machine_name}"
            ),
            timeout_message=(
                f"timed out waiting for {identity.machine_name} {target}; "
                f"check podman logs {identity.machine_name}"
            ),
            timeout_seconds=timeout_seconds,
            poll_interval_seconds=poll_interval_seconds,
        )

    def remove_container(self, identity, force: bool) -> None:
        command = ["podman", "rm"]
        if force:
            command.extend(["-f", "-t", "0"])
        command.append(identity.machine_name)
        self.run(command, stdout=subprocess.DEVNULL)

    def write_build_marker(self, gui: bool = False) -> None:
        self.write_marker(
            self.gui_build_marker if gui else self.build_marker,
            image_version=GUI_IMAGE_VERSION if gui else BASE_IMAGE_VERSION,
        )
