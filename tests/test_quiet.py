import io
import subprocess
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from agentic_sandbox.main import AgenticSandbox, AgenticSandboxError, Paths, main
from agentic_sandbox.mkosi_backend import MkosiBackend
from agentic_sandbox.podman_backend import PodmanBackend

from tests.helpers import make_paths


class TerminalOutput(io.StringIO):
    def isatty(self) -> bool:
        return True


class QuietTests(unittest.TestCase):
    def test_quiet_disables_spinners_and_preserves_command_output(self) -> None:
        for backend_type in (MkosiBackend, PodmanBackend):
            for command in ("create", "run"):
                for flags in ([], ["--quiet"]):
                    with (
                        self.subTest(
                            backend=backend_type.name, command=command, flags=flags
                        ),
                        tempfile.TemporaryDirectory() as tmpdir,
                    ):
                        paths = replace(Paths.detect(), state_dir=Path(tmpdir))
                        stdout = io.StringIO()
                        stderr = TerminalOutput()
                        calls = []

                        def runner(args, **kwargs):
                            calls.append(args)
                            if kwargs.get("capture_output"):
                                return subprocess.CompletedProcess(args, 0, "", "")
                            print("command output")
                            print("command error", file=sys.stderr)
                            return subprocess.CompletedProcess(args, 7)

                        with (
                            patch("agentic_sandbox.main.Paths.detect", return_value=paths),
                            patch.object(backend_type, "is_running", return_value=True),
                            patch("subprocess.run", side_effect=runner),
                            patch("sys.stdout", stdout),
                            patch("sys.stderr", stderr),
                        ):
                            result = main(
                                ["-b", backend_type.name, command, *flags]
                                + (["--", "example"] if command == "run" else [])
                            )

                        self.assertTrue(any(call[-1] == "true" for call in calls))
                        self.assertEqual(result, 7 if command == "run" else 0)
                        if flags:
                            self.assertEqual(
                                stdout.getvalue(),
                                "command output\n" if command == "run" else "",
                            )
                            self.assertEqual(
                                stderr.getvalue(),
                                "command error\n" if command == "run" else "",
                            )
                        else:
                            self.assertIn("Waiting for", stderr.getvalue())
                            if command == "run":
                                self.assertIn("command output\n", stdout.getvalue())
                                self.assertIn("command error\n", stderr.getvalue())

    def test_mkosi_wait_retries_reports_failures_and_clears_spinner(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            paths = make_paths(root)
            identity = AgenticSandbox(paths, root).identity_for()
            probes = 0
            sleeps = []

            def retry_runner(command, **kwargs):
                nonlocal probes
                if command[:3] == ["systemctl", "--user", "is-active"]:
                    return subprocess.CompletedProcess(command, 0, "active\n", "")
                probes += 1
                return subprocess.CompletedProcess(
                    command, 1 if probes == 1 else 0, "", ""
                )

            stream = TerminalOutput()
            backend = MkosiBackend(
                paths,
                runner=retry_runner,
                sleeper=sleeps.append,
                status_stream=stream,
                error_type=AgenticSandboxError,
            )
            backend.wait_for_machine(identity)
            self.assertEqual(probes, 2)
            self.assertEqual(sleeps, [1.0])
            self.assertTrue(stream.getvalue().endswith("\r"))

            for active, expected in (
                (False, "is not active"),
                (True, "timed out waiting"),
            ):
                with self.subTest(active=active):
                    stream = TerminalOutput()

                    def fail_runner(command, **kwargs):
                        if command[:3] == ["systemctl", "--user", "is-active"]:
                            return subprocess.CompletedProcess(
                                command,
                                0 if active else 3,
                                "active\n" if active else "inactive\n",
                                "",
                            )
                        return subprocess.CompletedProcess(command, 1, "", "")

                    backend = MkosiBackend(
                        paths,
                        runner=fail_runner,
                        status_stream=stream,
                        error_type=AgenticSandboxError,
                    )
                    with self.assertRaisesRegex(AgenticSandboxError, expected):
                        backend.wait_for_machine(identity, timeout_seconds=0)
                    self.assertTrue(stream.getvalue().endswith("\r"))
