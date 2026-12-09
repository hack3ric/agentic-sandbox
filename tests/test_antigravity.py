import os
import subprocess
import tempfile
import unittest
from pathlib import Path


class AntigravityInstallTests(unittest.TestCase):
    def test_install_hooks_propagate_failures_and_remove_temporary_installer(self) -> None:
        templates = Path(__file__).resolve().parents[1] / "agentic_sandbox"
        commands = {
            "podman": ["sh", str(templates / "podman/install-antigravity.sh")],
            "mkosi": ["sh", str(templates / "mkosi/mkosi.postinst")],
        }
        for backend, command in commands.items():
            for download_status, installer_status in ((0, 0), (22, 0), (0, 1)):
                with (
                    self.subTest(
                        backend=backend,
                        download_status=download_status,
                        installer_status=installer_status,
                    ),
                    tempfile.TemporaryDirectory(prefix="antigravity build ") as tmpdir,
                ):
                    root = Path(tmpdir)
                    buildroot = root / "image root"
                    (buildroot / "etc").mkdir(parents=True)
                    (buildroot / "etc/pacman.conf").write_text("[options]\n", encoding="utf-8")
                    bin_dir = root / "bin"
                    bin_dir.mkdir()
                    scripts = {
                        "fakeroot": "exit 0\n",
                        "mkosi-chroot": (
                            'printf "%s\\0" "$@" > "$TEST_CHROOT_ARGS"\n'
                            'exec "$@"\n'
                        ),
                        "curl": (
                            'printf "%s\\0" "$@" > "$TEST_DOWNLOAD_ARGS"\n'
                            'while [ "$1" != "-o" ]; do shift; done\n'
                            'printf "%s" "$2" > "$TEST_INSTALLER_PATH"\n'
                            'cp "$TEST_INSTALLER_SOURCE" "$2"\n'
                            'exit "$TEST_DOWNLOAD_STATUS"\n'
                        ),
                    }
                    for name, script in scripts.items():
                        path = bin_dir / name
                        path.write_text("#!/bin/sh\nset -eu\n" + script, encoding="utf-8")
                        path.chmod(0o755)
                    installer = root / "fake-installer.sh"
                    installer.write_text(
                        'printf "%s\\0" "$@" > "$TEST_INSTALLER_ARGS"\n'
                        'exit "$TEST_INSTALLER_STATUS"\n',
                        encoding="utf-8",
                    )
                    result = subprocess.run(
                        command,
                        env={
                            **os.environ,
                            "PATH": f"{bin_dir}:{os.defpath}",
                            "TMPDIR": str(root),
                            "BUILDROOT": str(buildroot),
                            "SRCDIR": str(templates / "mkosi"),
                            "TEST_CHROOT_ARGS": str(root / "chroot-args"),
                            "TEST_DOWNLOAD_ARGS": str(root / "download-args"),
                            "TEST_INSTALLER_ARGS": str(root / "installer-args"),
                            "TEST_INSTALLER_PATH": str(root / "installer-path"),
                            "TEST_INSTALLER_SOURCE": str(installer),
                            "TEST_DOWNLOAD_STATUS": str(download_status),
                            "TEST_INSTALLER_STATUS": str(installer_status),
                        },
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    self.assertEqual(
                        result.returncode, download_status or installer_status, result.stderr
                    )
                    downloaded = Path((root / "installer-path").read_text(encoding="utf-8"))
                    self.assertEqual(
                        (root / "download-args").read_text(encoding="utf-8").split("\0")[:-1],
                        [
                            "--proto", "=https", "--tlsv1.2", "-fsSL", "-o",
                            str(downloaded), "https://antigravity.google/cli/install.sh",
                        ],
                    )
                    self.assertFalse(downloaded.exists())
                    installer_args = root / "installer-args"
                    if download_status:
                        self.assertFalse(installer_args.exists())
                    else:
                        self.assertEqual(
                            installer_args.read_text(encoding="utf-8").split("\0")[:-1],
                            ["--dir", "/usr/local/bin"],
                        )
                    if backend == "mkosi":
                        self.assertEqual(
                            (root / "chroot-args").read_text(encoding="utf-8").split("\0")[:-1],
                            ["sh"],
                        )
