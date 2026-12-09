import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agentic_sandbox.main import AgenticSandboxError
from agentic_sandbox.mkosi_backend import MkosiBackend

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
        package = Path(__file__).resolve().parents[1] / "agentic_sandbox"
        script = package / "shared/install-antigravity.sh"
        for download_status, install_status in ((0, 0), (22, 0), (0, 1)):
            with (
                self.subTest(download=download_status, install=install_status),
                tempfile.TemporaryDirectory(prefix="antigravity build ") as tmpdir,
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
                    "https://antigravity.google/cli/install.sh",
                    (root / "download-args").read_text().splitlines(),
                )
                self.assertEqual(list(downloads.iterdir()), [])
                args = root / "install-args"
                if download_status:
                    self.assertFalse(args.exists())
                else:
                    self.assertEqual(args.read_text().splitlines(), ["--dir", "/usr/local/bin"])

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
                backend.ensure_mkosi_workspace()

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
        postinst = (
            Path(__file__).resolve().parents[1]
            / "agentic_sandbox" / "mkosi" / "mkosi.postinst"
        )
        with tempfile.TemporaryDirectory() as tmpdir:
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
            chroot.write_text('#!/bin/sh\ncat > "$BUILDROOT/chroot-script"\n', encoding="utf-8")
            chroot.chmod(0o755)
            result = subprocess.run(
                ["sh", str(postinst)],
                env={
                    **os.environ,
                    "BUILDROOT": str(root),
                    "SRCDIR": str(postinst.parent),
                    "PATH": f"{bin_dir}:{os.environ.get('PATH', os.defpath)}",
                    "TEST_KEYRING_CALLS": str(calls_file),
                },
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(result.returncode, 0, msg=result.stderr)
            self.assertEqual(
                (root / "chroot-script").read_bytes(),
                (postinst.parent.parent / "shared/install-antigravity.sh").read_bytes(),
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
                backend.ensure_mkosi_workspace()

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
                backend.ensure_mkosi_workspace()


if __name__ == "__main__":
    unittest.main()
