import json
import os
import subprocess
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from agentic_sandbox.main import AgenticSandboxError
from agentic_sandbox.mkosi_backend import (
    BASE_IMAGE_VERSION,
    IMAGE_FILENAME,
    MkosiBackend,
)

from tests.helpers import make_paths


class WorkspaceTests(unittest.TestCase):
    def test_mkosi_config_enables_network_and_installer_prerequisites(self) -> None:
        template = (
            Path(__file__).resolve().parents[1]
            / "agentic_sandbox" / "mkosi" / "mkosi.conf.in"
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            backend = MkosiBackend(make_paths(Path(tmpdir)))
            config = backend.render_template(template)
            self.assertIn("[Build]\nWithNetwork=yes", config)
            packages = next(
                line.removeprefix("Packages=").split(",")
                for line in config.splitlines() if line.startswith("Packages=")
            )
            self.assertIn("ca-certificates", packages)
            self.assertIn("curl", packages)

    def test_shared_installer_propagates_failures_and_cleans_up(self) -> None:
        installers = (
            ("antigravity", "https://antigravity.google/cli/install.sh", ["--dir", "/usr/local/bin"]),
            ("claude", "https://claude.ai/install.sh", ["latest"]),
        )
        for name, url, args in installers:
            with self.subTest(installer=name):
                self.check_shared_installer(name, url, args)

    def check_shared_installer(self, name: str, url: str, expected_args: list[str]) -> None:
        shared = Path(__file__).resolve().parents[1] / "agentic_sandbox" / "shared"
        script = shared / f"install-{name}.sh"
        for download_status, install_status in ((0, 0), (22, 0), (0, 1)):
            with (
                self.subTest(download=download_status, install=install_status),
                tempfile.TemporaryDirectory(prefix="installer build ") as tmpdir,
            ):
                root = Path(tmpdir)
                downloads = root / "downloads"
                downloads.mkdir()
                curl = root / "curl"
                curl.write_text(
                    '#!/bin/sh\nset -eu\n'
                    'printf "%s\\n" "$@" > download-args\n'
                    'while [ "$1" != "-o" ]; do shift; done\n'
                    'cp fake-installer "$2"\n'
                    'exit "$DOWNLOAD_STATUS"\n',
                    encoding="utf-8",
                )
                curl.chmod(0o755)
                link = root / "ln"
                link.write_text('#!/bin/sh\nprintf "%s\\n" "$@" > link-args\n', encoding="utf-8")
                link.chmod(0o755)
                (root / "fake-installer").write_text(
                    'printf "%s\\n" "$@" > install-args\nexit "$INSTALL_STATUS"\n',
                    encoding="utf-8",
                )
                result = subprocess.run(
                    ["sh", str(script)], cwd=root, capture_output=True, text=True,
                    env={
                        **os.environ,
                        "PATH": f"{root}:{os.defpath}",
                        "TMPDIR": str(downloads),
                        "DOWNLOAD_STATUS": str(download_status),
                        "INSTALL_STATUS": str(install_status),
                    },
                )
                self.assertEqual(result.returncode, download_status or install_status, result.stderr)
                self.assertIn(
                    url,
                    (root / "download-args").read_text().splitlines(),
                )
                self.assertEqual(list(downloads.iterdir()), [])
                args = root / "install-args"
                if download_status:
                    self.assertFalse(args.exists())
                else:
                    self.assertEqual(args.read_text().splitlines(), expected_args)
                if name == "claude" and not (download_status or install_status):
                    self.assertEqual(
                        (root / "link-args").read_text().splitlines()[-2:],
                        ["/root/.local/bin/claude", "/usr/local/bin/claude"],
                    )
                else:
                    self.assertFalse((root / "link-args").exists())

    def test_workspace_stages_mirrorlist_and_preserves_script_mode(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            paths = make_paths(root)
            (paths.template_dir / "mkosi.conf.in").write_text(
                "[Content]\nPackages=@PACKAGES@\n", encoding="utf-8"
            )
            postinst = paths.template_dir / "mkosi.postinst"
            postinst.write_text(
                "#!/bin/sh\nprintf '%s\n' '@PACKAGES@'\n", encoding="utf-8"
            )
            postinst.chmod(0o755)
            repart = paths.template_dir / "mkosi.extra/usr/lib/repart.d/10-root.conf"
            repart.parent.mkdir(parents=True, exist_ok=True)
            repart.write_text(
                "[Partition]\nType=root\nGrowFileSystem=yes\n",
                encoding="utf-8",
            )
            host_mirrorlist = root / "mirrorlist"
            host_mirrorlist.write_text(
                "Server = https://example.invalid/$repo/os/$arch\n",
                encoding="utf-8",
            )

            backend = MkosiBackend(paths, error_type=AgenticSandboxError)
            with patch(
                "agentic_sandbox.mkosi_backend.HOST_PACMAN_MIRRORLIST", host_mirrorlist
            ):
                backend.ensure_workspace()

            self.assertIn(
                "archlinux-keyring",
                (paths.image_dir / "mkosi.conf").read_text(encoding="utf-8"),
            )
            self.assertIn(
                "linux-headers",
                (paths.image_dir / "mkosi.conf").read_text(encoding="utf-8"),
            )
            self.assertIn(
                "sudo",
                (paths.image_dir / "mkosi.conf").read_text(encoding="utf-8"),
            )
            for relative in (
                Path("mkosi.sandbox/etc/pacman.d/mirrorlist"),
                Path("mkosi.extra/etc/pacman.d/mirrorlist"),
            ):
                self.assertEqual(
                    (paths.image_dir / relative).read_text(encoding="utf-8"),
                    host_mirrorlist.read_text(encoding="utf-8"),
                )
            self.assertEqual(
                (paths.image_dir / "mkosi.postinst").stat().st_mode & 0o777,
                0o755,
            )
            self.assertIn(
                "@PACKAGES@",
                (paths.image_dir / "mkosi.postinst").read_text(encoding="utf-8"),
            )
            self.assertEqual(
                (
                    paths.image_dir / "mkosi.extra/usr/lib/repart.d/10-root.conf"
                ).read_text(encoding="utf-8"),
                "[Partition]\nType=root\nGrowFileSystem=yes\n",
            )

    def test_postinst_configures_guest_and_runs_shared_installer(self) -> None:
        package = Path(__file__).resolve().parents[1] / "agentic_sandbox"
        with tempfile.TemporaryDirectory() as tmpdir:
            paths = replace(make_paths(Path(tmpdir)), template_dir=package / "mkosi")
            mirrorlist = Path(tmpdir) / "mirrorlist"
            mirrorlist.touch()
            with patch("agentic_sandbox.mkosi_backend.HOST_PACMAN_MIRRORLIST", mirrorlist):
                MkosiBackend(paths).ensure_workspace()
            root = Path(tmpdir) / "image root"
            (root / "etc").mkdir(parents=True)
            (root / "etc/pacman.conf").write_text("[options]\n", encoding="utf-8")
            bin_dir = Path(tmpdir) / "bin"
            bin_dir.mkdir()
            calls_file = Path(tmpdir) / "keyring-calls"
            pacman_key = bin_dir / "pacman-key"
            pacman_key.write_text(
                '#!/bin/sh\nprintf "%s\\0" pacman-key "$@" >> "$TEST_KEYRING_CALLS"\n',
                encoding="utf-8",
            )
            pacman_key.chmod(0o755)
            fakeroot = bin_dir / "fakeroot"
            fakeroot.write_text('#!/bin/sh\nexec "$@"\n', encoding="utf-8")
            fakeroot.chmod(0o755)
            chroot = bin_dir / "mkosi-chroot"
            chroot.write_text('#!/bin/sh\ncat > "$BUILDROOT/script-$*"\n', encoding="utf-8")
            chroot.chmod(0o755)
            result = subprocess.run(
                ["sh", str(paths.image_dir / "mkosi.postinst")],
                env={
                    **os.environ,
                    "BUILDROOT": str(root),
                    "SRCDIR": str(paths.image_dir),
                    "PATH": f"{bin_dir}:{os.environ.get('PATH', os.defpath)}",
                    "TEST_KEYRING_CALLS": str(calls_file),
                },
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(result.returncode, 0, msg=result.stderr)
            self.assertEqual(
                (root / "script-sh").read_bytes(),
                (package / "shared/install-antigravity.sh").read_bytes(),
            )
            self.assertEqual(
                (root / "script-runuser -u root -- sh").read_bytes(),
                (package / "shared/install-claude.sh").read_bytes(),
            )
            keyring = root / "etc/pacman.d/gnupg"
            self.assertTrue(keyring.is_dir())
            self.assertEqual(
                calls_file.read_text(encoding="utf-8").split("\0")[:-1],
                [
                    "pacman-key", "--gpgdir", str(keyring), "--init",
                    "pacman-key", "--gpgdir", str(keyring), "--populate", "archlinux",
                ],
            )
            sudoers = root / "etc/sudoers.d/someone"
            self.assertEqual(
                sudoers.read_text(encoding="utf-8").strip(),
                "someone ALL=(ALL) NOPASSWD: ALL",
            )
            self.assertEqual(sudoers.stat().st_mode & 0o777, 0o440)

    def test_workspace_materializes_symlink_descriptors(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            paths = make_paths(root)
            (paths.template_dir / "mask.service.symlink").write_text(
                "/dev/null\n",
                encoding="utf-8",
            )
            host_mirrorlist = root / "mirrorlist"
            host_mirrorlist.write_text(
                "Server = https://example.invalid/$repo/os/$arch\n",
                encoding="utf-8",
            )

            backend = MkosiBackend(paths, error_type=AgenticSandboxError)
            with patch(
                "agentic_sandbox.mkosi_backend.HOST_PACMAN_MIRRORLIST", host_mirrorlist
            ):
                backend.ensure_workspace()

            target = paths.image_dir / "mask.service"
            self.assertTrue(target.is_symlink())
            self.assertEqual(target.readlink(), Path("/dev/null"))

    def test_workspace_requires_host_mirrorlist(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            paths = make_paths(root)
            (paths.template_dir / "mkosi.conf.in").write_text(
                "[Content]\nPackages=@PACKAGES@\n", encoding="utf-8"
            )
            backend = MkosiBackend(paths, error_type=AgenticSandboxError)
            missing = root / "missing-mirrorlist"

            with (
                patch("agentic_sandbox.mkosi_backend.HOST_PACMAN_MIRRORLIST", missing),
                self.assertRaises(AgenticSandboxError),
            ):
                backend.ensure_workspace()

    def test_mkosi_image_build_checks_marker_version_and_disk_image(self) -> None:
        scenarios = (
            ("valid", {"image_version": BASE_IMAGE_VERSION}, True, False),
            ("missing_image", {"image_version": BASE_IMAGE_VERSION}, False, True),
            ("missing_version", {}, True, True),
            ("outdated_version", {"image_version": BASE_IMAGE_VERSION - 1}, True, True),
        )
        for name, marker_data, has_image, expects_build in scenarios:
            with self.subTest(scenario=name), tempfile.TemporaryDirectory() as tmpdir:
                paths = make_paths(Path(tmpdir))
                commands = []

                def runner(command, **kwargs):
                    commands.append(command)
                    (paths.image_dir / IMAGE_FILENAME).write_bytes(b"disk")
                    return subprocess.CompletedProcess(command, 0, "", "")

                backend = MkosiBackend(paths, runner=runner)
                paths.build_marker.write_text(
                    json.dumps(marker_data), encoding="utf-8"
                )
                if has_image:
                    (paths.image_dir / IMAGE_FILENAME).write_bytes(b"disk")

                backend.ensure_image_built()

                if expects_build:
                    self.assertEqual(commands, [backend.mkosi_cmd("-f", "build")])
                    marker = json.loads(paths.build_marker.read_text(encoding="utf-8"))
                    self.assertEqual(marker["image_dir"], str(paths.image_dir))
                    self.assertEqual(marker["image_version"], BASE_IMAGE_VERSION)
                    self.assertIn("updated_at", marker)
                else:
                    self.assertEqual(commands, [])

    def test_failed_mkosi_build_invalidates_marker(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            paths = make_paths(Path(tmpdir))

            def runner(command, **kwargs):
                self.assertFalse(paths.build_marker.exists())
                raise subprocess.CalledProcessError(1, command)

            backend = MkosiBackend(paths, runner=runner)
            backend.write_build_marker()

            with self.assertRaises(subprocess.CalledProcessError):
                backend.build_image()
            self.assertFalse(paths.build_marker.exists())


if __name__ == "__main__":
    unittest.main()
